"""Re-matching after a profile edit: the owner-side rewind and the retraction rule.

The arrival path answers the easy half of an edit -- the edited profile is
re-offered as a candidate and a newly qualifying pair gets recorded. These cover
the two halves it cannot reach: an edit that newly qualifies candidates already
sitting in the table (handled by rewinding the sweep cursor), and a recorded match
that has stopped being true (handled by moving it to ``stale``).

Repository and vector calls are mocked, so these run without infra.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.marketplace_config import (
    HardGate,
    MarketplaceConfig,
    MatchingConfig,
    MatchProfile,
    MatchSlot,
    load_marketplace_config,
)
from app.modules.discovery import interests

FIXTURES = Path(__file__).parent.parent / "test_config"

INTEREST_ID = "33333333-3333-4333-8333-333333333333"
OWNER_ID = "11111111-1111-4111-8111-111111111111"
CAND_ID = "22222222-2222-4222-8222-222222222222"
MATCH_ID = "44444444-4444-4444-8444-444444444444"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _config(profile: MatchProfile | None = None) -> MarketplaceConfig:
    cfg = load_marketplace_config(FIXTURES / "agriculture.yaml")
    if profile is not None:
        cfg.discovery.matching = MatchingConfig(default=profile)
    return cfg


def _geo_config(**over) -> MarketplaceConfig:
    """A config whose score turns entirely on one comparable field, so a test can
    move a pair across a threshold by editing that field alone."""
    return _config(MatchProfile(
        vector_weight=0.0,
        slots=[MatchSlot(name="geo", fields=["country"], comparator="scalar_eq", weight=1.0)],
        **over,
    ))


def _owner(profile_id: str = OWNER_ID, **fields) -> dict:
    return {
        "_id": profile_id, "id": profile_id, "user_id": "u-1",
        "participant_type": "producer", "status": "active",
        "fields": {"country": "Canada", "primary_crops": ["Wheat"], **fields},
    }


def _candidate(profile_id: str = CAND_ID, **fields) -> dict:
    return {
        "_id": profile_id, "id": profile_id, "user_id": "u-2",
        "participant_type": "buyer", "status": "active",
        "fields": {"org_name": "Acme Mills", "country": "Canada", **fields},
    }


def _interest(**over) -> dict:
    row = {
        "id": INTEREST_ID, "profile_id": OWNER_ID, "participant_type": "producer",
        "target_type": "buyer", "criteria": {}, "min_score": 0.5, "status": "active",
        "expires_at": None, "last_swept_at": _now(),
        "created_at": _now(), "updated_at": _now(),
    }
    row.update(over)
    return row


def _match(**over) -> dict:
    row = {
        "id": MATCH_ID, "interest_id": INTEREST_ID, "profile_id": OWNER_ID,
        "candidate_profile_id": CAND_ID, "score": 0.9, "score_breakdown": {},
        "state": "new", "scorer_version": "1", "matched_by": "arrival",
        "matched_at": _now(),
    }
    row.update(over)
    return row


class _Recorder:
    """Captures the state transitions a revalidation pass asks for."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    async def __call__(self, match_ids, state):
        self.calls.append((list(match_ids), state))
        return len(match_ids)

    def ids_moved_to(self, state: str) -> list[str]:
        out: list[str] = []
        for ids, s in self.calls:
            if s == state:
                out.extend(ids)
        return out


def _patches(
    *,
    matches: list[dict],
    interests_by_id: dict[str, dict],
    profiles: dict[str, dict],
    similarity: dict[str, float],
    embedding: list[float] | None,
    states: _Recorder,
    reset: AsyncMock | None = None,
):
    return (
        patch.object(interests.interests_repo, "reset_sweep_cursor",
                     new=reset or AsyncMock(return_value=1)),
        patch.object(interests.interests_repo, "matches_touching_profile",
                     new=AsyncMock(return_value=matches)),
        patch.object(interests.interests_repo, "interests_by_ids",
                     new=AsyncMock(return_value=interests_by_id)),
        patch.object(interests.interests_repo, "active_profiles_by_ids",
                     new=AsyncMock(return_value=profiles)),
        patch.object(interests.vector_service, "get_profile_embedding",
                     new=AsyncMock(return_value=embedding)),
        patch.object(interests.vector_service, "similarity_to_profiles",
                     new=AsyncMock(return_value=similarity)),
        patch.object(interests.interests_repo, "set_match_states", new=states),
    )


async def _revalidate(config, **kw) -> tuple[dict, _Recorder]:
    states = _Recorder()
    patches = _patches(states=states, **kw)
    for p in patches:
        p.start()
    try:
        result = await interests.revalidate_profile(config, CAND_ID)
    finally:
        for p in patches:
            p.stop()
    return result, states


# ── retraction ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_match_that_no_longer_qualifies_is_retired():
    """The candidate moved country, so the only scoring dimension now reads 0.0
    and the pair falls under its interest's threshold."""
    result, states = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest(min_score=0.5)},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate(country="Kenya")},
        similarity={CAND_ID: 0.0},
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 1
    assert states.ids_moved_to("stale") == [MATCH_ID]


@pytest.mark.asyncio
async def test_a_match_that_still_qualifies_is_left_alone():
    result, states = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest(min_score=0.5)},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result == {"cursors_reset": 1, "checked": 1, "retired": 0, "restored": 0}
    assert states.calls == [] or all(not ids for ids, _ in states.calls)


@pytest.mark.asyncio
async def test_a_newly_failed_hard_gate_retires_the_match():
    config = _geo_config(hard_gates=[
        HardGate(name="certs", field="certifications", op="present"),
    ])
    # A gated config makes the pass fetch escape hatches, which is the one place
    # revalidation reaches outside the mocked repository.
    with patch("app.modules.knowledge.active_escape_hatches",
               new=AsyncMock(return_value={})):
        result, states = await _revalidate(
            config,
            matches=[_match()],
            interests_by_id={INTEREST_ID: _interest(min_score=0.0)},
            profiles={OWNER_ID: _owner(), CAND_ID: _candidate(certifications=[])},
            similarity={CAND_ID: 0.9},
            embedding=[0.1] * 1536,
        )
    assert result["retired"] == 1


@pytest.mark.asyncio
async def test_a_candidate_that_is_no_longer_active_is_retired():
    """Absent from active_profiles_by_ids means deleted or suspended."""
    result, _ = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest()},
        profiles={OWNER_ID: _owner()},  # candidate missing
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 1


@pytest.mark.asyncio
async def test_criteria_that_no_longer_hold_retire_the_match():
    result, _ = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest(
            min_score=0.0, criteria={"country": "Canada"})},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate(country="Kenya")},
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 1


# ── restoration ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_stale_match_that_qualifies_again_is_restored():
    """Without this, one transient edit buries a match permanently: the row
    exists, so the already-recorded check stops any later pass finding it again."""
    result, states = await _revalidate(
        _geo_config(),
        matches=[_match(state="stale")],
        interests_by_id={INTEREST_ID: _interest(min_score=0.5)},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result["restored"] == 1
    assert states.ids_moved_to("new") == [MATCH_ID]


@pytest.mark.asyncio
async def test_a_stale_match_that_still_fails_is_not_restored():
    result, states = await _revalidate(
        _geo_config(),
        matches=[_match(state="stale")],
        interests_by_id={INTEREST_ID: _interest(min_score=0.5)},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate(country="Kenya")},
        similarity={CAND_ID: 0.0},
        embedding=[0.1] * 1536,
    )
    assert result == {"cursors_reset": 1, "checked": 1, "retired": 0, "restored": 0}
    assert states.ids_moved_to("new") == []


# ── what revalidation refuses to touch ───────────────────────────────────────


def test_the_revalidatable_states_are_an_allowlist():
    """A state introduced later -- "linked" once a deal exists, "dismissed" once
    the owner waved it away -- is protected from retraction by default, rather
    than by somebody remembering to come back here and exclude it."""
    assert interests.REVALIDATE_STATES == frozenset({"new", "stale"})
    assert "linked" not in interests.REVALIDATE_STATES
    assert "dismissed" not in interests.REVALIDATE_STATES


@pytest.mark.asyncio
async def test_only_allowlisted_states_are_even_fetched():
    """The protection is enforced in the query, so an acted-on match is never
    loaded, let alone re-scored."""
    states = _Recorder()
    fetch = AsyncMock(return_value=[])
    with patch.object(interests.interests_repo, "reset_sweep_cursor",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "matches_touching_profile", new=fetch), \
         patch.object(interests.interests_repo, "set_match_states", new=states):
        await interests.revalidate_profile(_geo_config(), CAND_ID)

    assert sorted(fetch.await_args.kwargs["states"]) == ["new", "stale"]


@pytest.mark.asyncio
async def test_a_missing_vector_leaves_every_row_untouched():
    """A transient indexing gap must not be read as "this is no longer a match"."""
    result, states = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest()},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={},
        embedding=None,  # owner has no stored vector
    )
    assert result["retired"] == 0
    assert result["restored"] == 0
    assert states.ids_moved_to("stale") == []


@pytest.mark.asyncio
async def test_a_candidate_absent_from_the_similarity_result_is_left_alone():
    result, _ = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest()},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={},  # candidate not indexed
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 0


# ── interest status ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_cancelled_interest_retires_its_matches():
    result, _ = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest(status="cancelled")},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 1


@pytest.mark.asyncio
async def test_a_paused_interest_keeps_its_matches():
    """A suspended owner can come back. Retiring their matches would lose them
    with nothing left to restore them, so "paused" is not a terminal status."""
    assert "paused" not in interests.TERMINAL_INTEREST_STATUSES
    result, states = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={INTEREST_ID: _interest(status="paused")},
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 0
    assert states.ids_moved_to("stale") == []


@pytest.mark.asyncio
async def test_a_vanished_interest_retires_its_matches():
    result, _ = await _revalidate(
        _geo_config(),
        matches=[_match()],
        interests_by_id={},  # interest row gone
        profiles={OWNER_ID: _owner(), CAND_ID: _candidate()},
        similarity={CAND_ID: 0.9},
        embedding=[0.1] * 1536,
    )
    assert result["retired"] == 1


# ── the owner-side rewind ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_sweep_cursor_is_rewound_even_with_no_recorded_matches():
    """The rewind is the half of an edit the arrival path cannot reach: candidates
    already in the table that this profile previously scored too low."""
    reset = AsyncMock(return_value=3)
    states = _Recorder()
    with patch.object(interests.interests_repo, "reset_sweep_cursor", new=reset), \
         patch.object(interests.interests_repo, "matches_touching_profile",
                      new=AsyncMock(return_value=[])), \
         patch.object(interests.interests_repo, "set_match_states", new=states):
        result = await interests.revalidate_profile(_geo_config(), CAND_ID)

    reset.assert_awaited_once_with(CAND_ID)
    assert result == {"cursors_reset": 3, "checked": 0, "retired": 0, "restored": 0}


# ── cost ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_batch_costs_one_similarity_query_per_interest_not_per_match():
    """Twelve matches under two interests must not be twelve round trips."""
    matches = []
    interests_by_id = {}
    profiles = {OWNER_ID: _owner()}
    similarity = {}
    for n in range(12):
        cand = f"5{n:07d}-2222-4222-8222-222222222222"
        interest_id = INTEREST_ID if n % 2 else "66666666-6666-4666-8666-666666666666"
        matches.append(_match(
            id=f"7{n:07d}-4444-4444-8444-444444444444",
            interest_id=interest_id, candidate_profile_id=cand,
        ))
        interests_by_id[interest_id] = _interest(id=interest_id)
        profiles[cand] = _candidate(cand)
        similarity[cand] = 0.9

    states = _Recorder()
    sim = AsyncMock(return_value=similarity)
    emb = AsyncMock(return_value=[0.1] * 1536)
    with patch.object(interests.interests_repo, "reset_sweep_cursor",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "matches_touching_profile",
                      new=AsyncMock(return_value=matches)), \
         patch.object(interests.interests_repo, "interests_by_ids",
                      new=AsyncMock(return_value=interests_by_id)), \
         patch.object(interests.interests_repo, "active_profiles_by_ids",
                      new=AsyncMock(return_value=profiles)) as profiles_mock, \
         patch.object(interests.vector_service, "get_profile_embedding", new=emb), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=sim), \
         patch.object(interests.interests_repo, "set_match_states", new=states):
        result = await interests.revalidate_profile(_geo_config(), CAND_ID)

    assert result["checked"] == 12
    assert sim.await_count == 2
    assert emb.await_count == 2
    assert profiles_mock.await_count == 1


# ── the sweep retires matches of interests whose window closed ───────────────


@pytest.mark.asyncio
async def test_the_sweep_retires_matches_of_expired_interests():
    """Nothing edits a profile when a date passes, so revalidation would never
    reach these rows. The sweep is the only pass that notices an elapsed window."""
    retire = AsyncMock(return_value=4)
    with patch.object(interests.interests_repo, "expire_elapsed_interests",
                      new=AsyncMock(return_value=2)), \
         patch.object(interests.interests_repo, "retire_matches_of_dead_interests",
                      new=retire), \
         patch.object(interests.interests_repo, "interests_due_for_sweep",
                      new=AsyncMock(return_value=[])):
        result = await interests.sweep(_config())

    assert result["expired"] == 2
    assert result["retired"] == 4
    kwargs = retire.await_args.kwargs
    assert sorted(kwargs["dead_statuses"]) == ["cancelled", "expired"]
    assert kwargs["live_states"] == ["new"]
    assert kwargs["state"] == "stale"


@pytest.mark.asyncio
async def test_the_sweep_does_not_re_retire_an_already_stale_match():
    """Only ``new`` rows are swept into ``stale``, so a row that was already
    retired is not rewritten on every tick."""
    retire = AsyncMock(return_value=0)
    with patch.object(interests.interests_repo, "expire_elapsed_interests",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "retire_matches_of_dead_interests",
                      new=retire), \
         patch.object(interests.interests_repo, "interests_due_for_sweep",
                      new=AsyncMock(return_value=[])):
        await interests.sweep(_config())

    assert "stale" not in retire.await_args.kwargs["live_states"]
