"""Deferred matching: standing interests, the arrival path and the sweep.

Repository and vector calls are mocked, so these run without infra. The database
constraint that guarantees dedup cannot be exercised here -- that needs Postgres,
and lives in the integration test -- so the unit tests assert the layer above it:
that a pair already recorded is not scored again, and that both paths hand
identically shaped rows to the same recorder.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.core.marketplace_config import load_marketplace_config
from app.modules.discovery import interests, matching, scoring

FIXTURES = Path(__file__).parent.parent / "test_config"

# Real UUIDs throughout: the rows these tests build land in NOT NULL uuid columns,
# so readable ids would let a test pass while the real insert fails.
INTEREST_ID = "33333333-3333-4333-8333-333333333333"
OWNER_ID = "11111111-1111-4111-8111-111111111111"


def _config():
    return load_marketplace_config(FIXTURES / "agriculture.yaml")


def _now():
    return datetime.now(timezone.utc)


def _producer(profile_id: str = OWNER_ID, user_id: str = "u-1") -> dict:
    return {
        "_id": profile_id,
        "id": profile_id,
        "user_id": user_id,
        "participant_type": "producer",
        "status": "active",
        "fields": {
            "farm_name": "North Ridge",
            "country": "Canada",
            "primary_crops": ["Wheat", "Barley"],
        },
    }


def _buyer(profile_id: str = "b-1", fields: dict | None = None) -> dict:
    base = {"org_name": "Acme Mills", "country": "Canada"}
    if fields:
        base.update(fields)
    return {
        "_id": profile_id,
        "id": profile_id,
        "user_id": f"user-{profile_id}",
        "participant_type": "buyer",
        "status": "active",
        "fields": base,
    }


def _interest(**over) -> dict:
    row = {
        "id": INTEREST_ID,
        "profile_id": OWNER_ID,
        "participant_type": "producer",
        "target_type": "buyer",
        "criteria": {},
        "min_score": 0.0,
        "status": "active",
        "expires_at": None,
        "last_swept_at": None,
        "created_at": _now(),
        "updated_at": _now(),
    }
    row.update(over)
    return row


# ── criteria_match ───────────────────────────────────────────────────────────


def test_empty_criteria_matches_anything():
    assert interests.criteria_match({}, {"country": "Canada"}) is True


def test_scalar_equality():
    assert interests.criteria_match({"country": "Canada"}, {"country": "Canada"}) is True
    assert interests.criteria_match({"country": "Canada"}, {"country": "Brazil"}) is False


def test_missing_field_fails_rather_than_passing():
    """A condition on a field the candidate does not have is not satisfied. The
    opposite reading would make an incomplete profile match every interest."""
    assert interests.criteria_match({"country": "Canada"}, {}) is False


def test_list_condition_is_membership():
    assert interests.criteria_match({"country": ["Canada", "US"]}, {"country": "US"}) is True
    assert interests.criteria_match({"country": ["Canada", "US"]}, {"country": "Brazil"}) is False


def test_list_field_against_list_condition_needs_one_in_common():
    assert interests.criteria_match(
        {"primary_crops": ["Wheat", "Oats"]}, {"primary_crops": ["Barley", "Wheat"]}
    ) is True
    assert interests.criteria_match(
        {"primary_crops": ["Oats"]}, {"primary_crops": ["Barley", "Wheat"]}
    ) is False


def test_scalar_condition_against_list_field_is_containment():
    assert interests.criteria_match({"primary_crops": "Wheat"}, {"primary_crops": ["Wheat"]}) is True


def test_range_condition():
    assert interests.criteria_match({"volume": {"min": 100}}, {"volume": 500}) is True
    assert interests.criteria_match({"volume": {"min": 100}}, {"volume": 50}) is False
    assert interests.criteria_match({"volume": {"min": 100, "max": 400}}, {"volume": 500}) is False


def test_range_against_a_non_numeric_value_fails_closed():
    assert interests.criteria_match({"volume": {"min": 100}}, {"volume": "lots"}) is False


# ── the shared scorer ────────────────────────────────────────────────────────


def test_scorer_is_the_one_matching_uses():
    """The regression guard for the extraction: if someone reintroduces a second
    copy of the arithmetic in matching.py, this stops passing."""
    assert matching.score_pair is scoring.score_pair


def test_legacy_blend_matches_the_published_weights():
    config = _config()
    scored = scoring.score_pair(
        config,
        match_profile=None,
        self_fields={"country": "Canada"},
        cand_fields={"country": "Canada"},
        vector_score=0.6,
    )
    # 0.7 * 0.6 + 0.3 * 1.0
    assert scored.score == pytest.approx(0.72)
    assert scored.eligible is True
    assert scored.breakdown["field_overlap"] == pytest.approx(1.0)


def test_breakdown_carries_no_scorer_version():
    """Provenance belongs on the durable row, not in the API's score explanation.
    The response shape must stay exactly what it was before scoring.py existed."""
    scored = scoring.score_pair(
        _config(), match_profile=None, self_fields={}, cand_fields={}, vector_score=0.5
    )
    assert "scorer_version" not in scored.breakdown


# ── the arrival path ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_arrival_records_a_match_for_a_waiting_interest():
    """Real UUIDs here on purpose: the row carries them into NOT NULL columns, so a
    test using readable ids would assert nothing about what actually gets written."""
    config = _config()
    owner_id = OWNER_ID
    cand_id = "22222222-2222-4222-8222-222222222222"
    interest_id = INTEREST_ID

    arrival = _buyer(cand_id)
    owner = _producer(owner_id)
    recorded: list[list[dict]] = []

    async def fake_record(rows):
        recorded.append(rows)
        return len(rows)

    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            side_effect=lambda pid: arrival if pid == cand_id else owner)), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[_interest(id=interest_id, profile_id=owner_id)])), \
         patch.object(interests.interests_repo, "active_profiles_by_ids", new=AsyncMock(
            return_value={owner_id: owner})), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=AsyncMock(
            return_value={owner_id: 0.8})), \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value=set())), \
         patch.object(interests.interests_repo, "record_matches", new=fake_record), \
         patch("app.modules.activity.service.record", new=AsyncMock()):
        result = await interests.match_arrival(config, cand_id)

    assert result == {"interests": 1, "matches": 1}
    row = recorded[0][0]
    assert str(row["candidate_profile_id"]) == cand_id
    assert str(row["profile_id"]) == owner_id
    assert str(row["interest_id"]) == interest_id
    assert row["matched_by"] == "arrival"
    assert row["scorer_version"] == scoring.SCORER_VERSION
    assert row["state"] == "new"
    assert row["score"] > 0


@pytest.mark.asyncio
async def test_an_unusable_id_drops_one_pair_not_the_batch():
    """An id that will not coerce must not reach the insert as a NULL: that fails
    the whole statement and loses the good rows beside the bad one."""
    owner_id = OWNER_ID
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            side_effect=lambda pid: _buyer("not-a-uuid") if pid == "not-a-uuid"
            else _producer(owner_id))), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[_interest(profile_id=owner_id)])), \
         patch.object(interests.interests_repo, "active_profiles_by_ids", new=AsyncMock(
            return_value={owner_id: _producer(owner_id)})), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=AsyncMock(
            return_value={owner_id: 0.9})), \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value=set())), \
         patch.object(interests.interests_repo, "record_matches", new=AsyncMock()) as rec:
        result = await interests.match_arrival(_config(), "not-a-uuid")
    assert result["matches"] == 0
    rec.assert_not_awaited()


@pytest.mark.asyncio
async def test_arrival_with_no_waiting_interest_does_nothing():
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_buyer())), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[])):
        result = await interests.match_arrival(_config(), "b-1")
    assert result == {"interests": 0, "matches": 0}


@pytest.mark.asyncio
async def test_arrival_before_indexing_defers_to_the_sweep():
    """No embedding yet means the pair cannot be scored. It must be left for a later
    pass, never written with a guessed score -- the unique constraint would make
    that wrong score permanent."""
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_buyer())), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[_interest()])), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=None)), \
         patch.object(interests.interests_repo, "record_matches", new=AsyncMock()) as rec:
        result = await interests.match_arrival(_config(), "b-1")
    assert result["matches"] == 0
    rec.assert_not_awaited()


@pytest.mark.asyncio
async def test_arrival_below_the_threshold_is_not_recorded():
    config = _config()
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            side_effect=lambda pid: _buyer("b-9") if pid == "b-9" else _producer())), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[_interest(min_score=0.95)])), \
         patch.object(interests.interests_repo, "active_profiles_by_ids", new=AsyncMock(
            return_value={OWNER_ID: _producer()})), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=AsyncMock(
            return_value={"p-1": 0.2})), \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value=set())), \
         patch.object(interests.interests_repo, "record_matches", new=AsyncMock()) as rec:
        result = await interests.match_arrival(config, "b-9")
    assert result["matches"] == 0
    rec.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_pair_already_recorded_is_not_scored_again():
    """Cost saving in front of the constraint. The constraint is still the
    guarantee; this keeps a sweep from re-scoring its whole history every tick."""
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            side_effect=lambda pid: _buyer("b-9") if pid == "b-9" else _producer())), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[_interest()])), \
         patch.object(interests.interests_repo, "active_profiles_by_ids", new=AsyncMock(
            return_value={OWNER_ID: _producer()})), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=AsyncMock(
            return_value={OWNER_ID: 0.9})), \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value={"b-9"})), \
         patch.object(interests.interests_repo, "record_matches", new=AsyncMock()) as rec:
        result = await interests.match_arrival(_config(), "b-9")
    assert result["matches"] == 0
    rec.assert_not_awaited()


@pytest.mark.asyncio
async def test_criteria_exclude_a_candidate_before_scoring():
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            side_effect=lambda pid: _buyer("b-9", {"country": "Brazil"})
            if pid == "b-9" else _producer())), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=[_interest(criteria={"country": "Canada"})])), \
         patch.object(interests.interests_repo, "active_profiles_by_ids", new=AsyncMock(
            return_value={OWNER_ID: _producer()})), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=AsyncMock(
            return_value={OWNER_ID: 0.99})), \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value=set())), \
         patch.object(interests.interests_repo, "record_matches", new=AsyncMock()) as rec:
        result = await interests.match_arrival(_config(), "b-9")
    assert result["matches"] == 0
    rec.assert_not_awaited()


# ── the sweep ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sweep_finds_what_arrival_missed_and_labels_it():
    config = _config()
    owner_id = OWNER_ID
    cand_id = "44444444-4444-4444-8444-444444444444"
    changed = _buyer(cand_id)
    cursor = _now()
    recorded: list[dict] = []

    async def fake_record(rows):
        recorded.extend(rows)
        return len(rows)

    with patch.object(interests.interests_repo, "retire_matches_of_dead_interests",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "expire_elapsed_interests", new=AsyncMock(
            return_value=0)), \
         patch.object(interests.interests_repo, "interests_due_for_sweep", new=AsyncMock(
            return_value=[_interest(profile_id=owner_id)])), \
         patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer(owner_id))), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.interests_repo, "candidate_profiles_changed_since",
                      new=AsyncMock(return_value=([changed], cursor))), \
         patch.object(interests.vector_service, "similarity_to_profiles", new=AsyncMock(
            return_value={cand_id: 0.85})), \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value=set())), \
         patch.object(interests.interests_repo, "record_matches", new=fake_record), \
         patch.object(interests.interests_repo, "mark_swept", new=AsyncMock()) as swept, \
         patch("app.modules.activity.service.record", new=AsyncMock()):
        result = await interests.sweep(config)

    assert result["matches"] == 1
    assert recorded[0]["matched_by"] == "sweep"
    # The cursor advances to the newest change actually seen, not to "now": a
    # profile written mid-tick must not be skipped.
    swept.assert_awaited_once()
    assert swept.await_args.kwargs["cursor"] == cursor


@pytest.mark.asyncio
async def test_sweep_retires_elapsed_interests_first():
    with patch.object(interests.interests_repo, "retire_matches_of_dead_interests",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "expire_elapsed_interests", new=AsyncMock(
            return_value=3)), \
         patch.object(interests.interests_repo, "interests_due_for_sweep", new=AsyncMock(
            return_value=[])):
        result = await interests.sweep(_config())
    assert result == {
        "expired": 3, "retired": 0, "interests": 0, "candidates": 0, "matches": 0,
    }


@pytest.mark.asyncio
async def test_sweep_pauses_an_interest_whose_owner_is_gone():
    with patch.object(interests.interests_repo, "retire_matches_of_dead_interests",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "expire_elapsed_interests", new=AsyncMock(
            return_value=0)), \
         patch.object(interests.interests_repo, "interests_due_for_sweep", new=AsyncMock(
            return_value=[_interest()])), \
         patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=None)), \
         patch.object(interests.interests_repo, "set_interest_status",
                      new=AsyncMock()) as status:
        result = await interests.sweep(_config())
    assert result["matches"] == 0
    status.assert_awaited_once_with(INTEREST_ID, "paused")


@pytest.mark.asyncio
async def test_sweep_does_not_advance_the_cursor_when_nothing_changed():
    """A null high-water mark means no candidate was seen. Writing a cursor anyway
    would skip every profile created before the next tick."""
    with patch.object(interests.interests_repo, "retire_matches_of_dead_interests",
                      new=AsyncMock(return_value=0)), \
         patch.object(interests.interests_repo, "expire_elapsed_interests", new=AsyncMock(
            return_value=0)), \
         patch.object(interests.interests_repo, "interests_due_for_sweep", new=AsyncMock(
            return_value=[_interest()])), \
         patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer())), \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.interests_repo, "candidate_profiles_changed_since",
                      new=AsyncMock(return_value=([], None))), \
         patch.object(interests.interests_repo, "mark_swept", new=AsyncMock()) as swept:
        await interests.sweep(_config())
    swept.assert_not_awaited()


# ── creating an interest ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_requires_ownership():
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer(user_id="someone-else"))):
        with pytest.raises(ForbiddenError):
            await interests.create_interest(
                _config(), profile_id="p-1", type_slug="producer",
                viewer={"_id": "intruder", "role": "user"},
            )


@pytest.mark.asyncio
async def test_create_rejects_an_inactive_profile():
    inactive = _producer() | {"status": "pending"}
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=inactive)):
        with pytest.raises(AppError):
            await interests.create_interest(
                _config(), profile_id="p-1", type_slug="producer",
                viewer={"_id": "u-1", "role": "user"},
            )


@pytest.mark.asyncio
async def test_create_rejects_an_already_past_window():
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer())):
        with pytest.raises(AppError):
            await interests.create_interest(
                _config(), profile_id="p-1", type_slug="producer",
                viewer={"_id": "u-1", "role": "user"},
                expires_at=_now() - timedelta(days=1),
            )


@pytest.mark.asyncio
async def test_registering_the_same_need_twice_returns_the_first():
    """A retried request must not leave two interests that each notify."""
    existing = _interest(criteria={"country": "Canada"})
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer())), \
         patch.object(interests.interests_repo, "list_interests_for_profile", new=AsyncMock(
            return_value=[existing])), \
         patch.object(interests.interests_repo, "create_interest", new=AsyncMock()) as create:
        out = await interests.create_interest(
            _config(), profile_id="p-1", type_slug="producer",
            viewer={"_id": "u-1", "role": "user"},
            target_type="buyer", criteria={"country": "Canada"},
        )
    assert out["id"] == INTEREST_ID
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_profile_cannot_hoard_interests():
    many = [_interest(id=f"0000000{n%10}-0000-4000-8000-00000000000{n%10}", criteria={"n": n})
            for n in range(interests.MAX_INTERESTS_PER_PROFILE)]
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer())), \
         patch.object(interests.interests_repo, "list_interests_for_profile", new=AsyncMock(
            return_value=many)):
        with pytest.raises(AppError):
            await interests.create_interest(
                _config(), profile_id="p-1", type_slug="producer",
                viewer={"_id": "u-1", "role": "user"}, criteria={"fresh": True},
            )


@pytest.mark.asyncio
async def test_matches_are_owner_only():
    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_producer(user_id="someone-else"))):
        with pytest.raises(ForbiddenError):
            await interests.list_matches(
                profile_id="p-1", viewer={"_id": "intruder", "role": "user"},
            )


@pytest.mark.asyncio
async def test_cancel_rejects_an_unknown_interest():
    with patch.object(interests.interests_repo, "get_interest", new=AsyncMock(
            return_value=None)):
        with pytest.raises(NotFoundError):
            await interests.cancel_interest(
                interest_id="nope", viewer={"_id": "u-1", "role": "user"},
            )


@pytest.mark.asyncio
async def test_arrival_fetches_owners_in_one_batch():
    """Many interests waiting on the same type must not mean one query each. This is
    the guard against quietly reintroducing an N+1 on the arrival path."""
    owners = {f"5555555{n}-5555-4555-8555-55555555555{n}": None for n in range(5)}
    owner_ids = list(owners)
    rows = [_interest(id=f"6666666{n}-6666-4666-8666-66666666666{n}", profile_id=oid)
            for n, oid in enumerate(owner_ids)]
    profiles = {oid: _producer(oid) for oid in owner_ids}

    with patch.object(interests.profiles_repo, "get_profile_by_id", new=AsyncMock(
            return_value=_buyer("77777777-7777-4777-8777-777777777777"))), \
         patch.object(interests.interests_repo, "interests_seeking", new=AsyncMock(
            return_value=rows)), \
         patch.object(interests.interests_repo, "active_profiles_by_ids",
                      new=AsyncMock(return_value=profiles)) as batch, \
         patch.object(interests.vector_service, "get_profile_embedding", new=AsyncMock(
            return_value=[0.1] * 1536)), \
         patch.object(interests.vector_service, "similarity_to_profiles",
                      new=AsyncMock(return_value={oid: 0.9 for oid in owner_ids})) as sim, \
         patch.object(interests.interests_repo, "existing_candidate_ids", new=AsyncMock(
            return_value=set())), \
         patch.object(interests.interests_repo, "record_matches", new=AsyncMock(
            return_value=1)), \
         patch("app.modules.activity.service.record", new=AsyncMock()):
        result = await interests.match_arrival(_config(), "77777777-7777-4777-8777-777777777777")

    assert result["interests"] == 5
    batch.assert_awaited_once()
    sim.assert_awaited_once()
    assert set(batch.await_args.args[0]) == set(owner_ids)
