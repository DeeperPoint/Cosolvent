"""Deferred matching: remember an interest, match it when the counterpart arrives.

THE PROBLEM

``suggested_matches`` scores candidates inside a request and returns them. Nothing
is kept. So the system can answer "who matches me now" and cannot answer "tell me
when someone does". A buyer who looks in January and finds nobody is told nothing
when the supplier they needed registers in March.

WHY THERE IS NO WAITING POLICY HERE

The dynamic-matching literature splits on when to match. Akbarpour, Li and Oveis
Gharan (JPE 2020) show that waiting to thicken the market beats transacting fast --
but only when you can tell who is about to leave. Bäumler, Bullinger, Kober and Zhu
(EC'23) show that a *guaranteed sojourn time* makes instantaneous matching near
optimal even in a thin market, and say plainly that sojourn behaviour can matter as
much as thickness.

This market sits in the second case, and not marginally: availability windows are
structural and already in the schema. Capacity offered for Q3 is available until Q3;
a harvest until it is sold. Because the bound is known, matching on arrival is the
right policy, so this module has no batching window, no holding queue and no global
optimiser. Akbarpour et al. also find that naive local algorithms land close to
optimal, so there is no case for building the clever version either.

What is left is mechanism, not policy: persist the interest, and evaluate it when
the counterpart shows up. That is all this module does.

THREE PATHS, ONE SCORER

``match_arrival`` runs when a profile is indexed. ``sweep`` runs on a timer and is
the safety net: if Redis was down, the worker died, or the vector index had not
caught up when the arrival fired, the pair is still found on a later pass. Both call
``_score_and_record``, and that function calls ``discovery.scoring.score_pair``. The
duplication that would otherwise let the live API, the arrival path and the sweep
drift apart is structurally impossible rather than merely discouraged.

``revalidate_profile`` is the third path and the only one that writes to matches
that already exist. It runs after a material profile edit and answers the question
the other two cannot: not "is this a match" but "is this still a match". It calls
the same ``score_pair``, so a pair it retires is one the live API would also
decline to return.

Re-finding a pair is free: the unique constraint on (interest_id,
candidate_profile_id) turns the second writer into a no-op, so the sweep can be as
redundant as it likes without ever notifying anyone twice.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.discovery import interests_repository as interests_repo
from app.modules.discovery import vector_service
from app.modules.discovery.matching import _resolve_target_type
from app.modules.discovery.scoring import SCORER_VERSION, score_pair
from app.modules.profiles import repository as profiles_repo

logger = logging.getLogger("cosolvent.interests")

# How many interests one sweep tick processes. The tick is cheap and frequent, so a
# modest batch keeps any single run short; a backlog drains over consecutive ticks
# in cursor order rather than in one long transaction.
SWEEP_BATCH = 50

# How many changed candidate profiles one interest considers per tick. Bounds the
# first sweep of a brand-new interest, which has a null cursor and would otherwise
# scan the entire target population in one go.
SWEEP_CANDIDATES = 200

MAX_INTERESTS_PER_PROFILE = 20

# The states revalidation is allowed to move. An allowlist, not a skip list: a
# state introduced later -- "linked" once a deal exists, "dismissed" once the
# owner has waved it away -- is protected from retraction without having to
# remember to come back here and exclude itself. That is the "never retract a
# match somebody has acted on" rule, enforced by default rather than by vigilance.
MATCH_STATE_NEW = "new"
MATCH_STATE_STALE = "stale"
REVALIDATE_STATES = frozenset({MATCH_STATE_NEW, MATCH_STATE_STALE})

# Interest statuses whose matches should stop being offered. "paused" is absent on
# purpose: a suspended owner is a recoverable state, and retiring their matches
# would lose them with nothing to restore them.
TERMINAL_INTEREST_STATUSES = frozenset({"cancelled", "expired"})

# How many recorded matches one revalidation pass examines. An edit by a
# participant with a very large match history must not turn into an unbounded
# job; what this pass does not reach, the sweep's own re-scoring reaches later.
REVALIDATE_LIMIT = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Creating and reading interests ───────────────────────────────────────────


async def create_interest(
    config: MarketplaceConfig,
    *,
    profile_id: str,
    type_slug: str,
    viewer: dict[str, Any],
    target_type: str | None = None,
    criteria: dict[str, Any] | None = None,
    min_score: float = 0.0,
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Persist one standing interest for ``profile_id``.

    Authorization mirrors ``suggested_matches`` exactly: the profile's owner or an
    admin, never anonymous. An interest is a private instruction to the matcher, so
    anything weaker would let one participant have the engine watch another's market
    on their behalf.
    """
    profile = await profiles_repo.get_profile_by_id(profile_id)
    if not profile or profile.get("participant_type") != type_slug:
        raise NotFoundError("Profile not found")
    if profile.get("status") != "active":
        raise AppError("A standing interest needs an active profile", status_code=409)

    is_owner = str(viewer.get("_id", "")) == str(profile.get("user_id", ""))
    is_admin = viewer.get("role") == "admin"
    if not (is_owner or is_admin):
        raise ForbiddenError("Standing interests belong to the profile owner only")

    resolved_target = _resolve_target_type(config, type_slug, target_type)

    if expires_at is not None and expires_at <= _now():
        raise AppError("expires_at is already past", status_code=422)

    existing = await interests_repo.list_interests_for_profile(profile_id, status="active")
    if len(existing) >= MAX_INTERESTS_PER_PROFILE:
        raise AppError(
            f"A profile may hold at most {MAX_INTERESTS_PER_PROFILE} active interests",
            status_code=409,
        )
    # Re-registering the same need is a no-op rather than an error: a client that
    # retries a request must not accumulate duplicate interests that each notify.
    for row in existing:
        if row["target_type"] == resolved_target and row["criteria"] == (criteria or {}):
            return row

    created = await interests_repo.create_interest(
        profile_id=profile_id,
        participant_type=type_slug,
        target_type=resolved_target,
        criteria=criteria or {},
        min_score=max(0.0, min(float(min_score), 1.0)),
        expires_at=expires_at,
    )
    if created is None:
        raise AppError("Could not record the standing interest")
    logger.info(
        "standing interest %s: %s seeking %s", created["id"], type_slug, resolved_target
    )
    return created


async def list_interests(
    *, profile_id: str, viewer: dict[str, Any], status: str | None = "active"
) -> list[dict[str, Any]]:
    await _require_owner_or_admin(profile_id, viewer)
    return await interests_repo.list_interests_for_profile(profile_id, status=status)


async def cancel_interest(*, interest_id: str, viewer: dict[str, Any]) -> bool:
    interest = await interests_repo.get_interest(interest_id)
    if interest is None:
        raise NotFoundError("Standing interest not found")
    await _require_owner_or_admin(interest["profile_id"], viewer)
    return await interests_repo.set_interest_status(interest_id, "cancelled")


async def list_matches(
    *, profile_id: str, viewer: dict[str, Any], states: list[str] | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    await _require_owner_or_admin(profile_id, viewer)
    # A retired match is kept, not deleted, so "why did that disappear" stays
    # answerable -- but it is out of the default listing, because the point of
    # retiring it was to stop offering it. Asking for state=stale still returns it.
    return await interests_repo.list_matches_for_profile(
        profile_id,
        states=states,
        exclude_states=[MATCH_STATE_STALE],
        limit=limit,
    )


async def _require_owner_or_admin(profile_id: str, viewer: dict[str, Any]) -> dict[str, Any]:
    profile = await profiles_repo.get_profile_by_id(profile_id)
    if not profile:
        raise NotFoundError("Profile not found")
    if viewer.get("role") == "admin":
        return profile
    if str(viewer.get("_id", "")) != str(profile.get("user_id", "")):
        raise ForbiddenError("Standing interests belong to the profile owner only")
    return profile


# ── Criteria ─────────────────────────────────────────────────────────────────


def criteria_match(criteria: dict[str, Any], fields: dict[str, Any]) -> bool:
    """Whether a candidate's fields satisfy an interest's structured conditions.

    Deliberately narrow, and narrower than search filters: equality, membership when
    the condition names several acceptable values, and ``{"min": x, "max": y}`` for
    ranges. A standing interest runs unattended against profiles its owner never
    sees, so an expressive condition language here would be a way to probe private
    values by observing which arrivals produce a match. Anything richer belongs in
    the scorer, where weights make a near miss a lower score rather than a yes/no
    oracle.
    """
    for key, want in (criteria or {}).items():
        have = fields.get(key)
        if isinstance(want, dict) and ("min" in want or "max" in want):
            try:
                value = float(have)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return False
            if "min" in want and value < float(want["min"]):
                return False
            if "max" in want and value > float(want["max"]):
                return False
            continue
        if isinstance(want, list):
            if isinstance(have, list):
                if not set(map(str, have)) & set(map(str, want)):
                    return False
            elif str(have) not in {str(w) for w in want}:
                return False
            continue
        if isinstance(have, list):
            if str(want) not in {str(h) for h in have}:
                return False
            continue
        if have != want:
            return False
    return True


# ── The one place matches are scored and written ─────────────────────────────


async def _score_and_record(
    config: MarketplaceConfig,
    *,
    interest: dict[str, Any],
    owner_fields: dict[str, Any],
    candidates: list[dict[str, Any]],
    similarity: dict[str, float],
    matched_by: str,
    hatches_by_gate: dict[str, list[dict[str, Any]]],
) -> int:
    """Score candidates against one interest and persist those that qualify.

    The single write path for both the arrival task and the sweep. Returns the
    number of rows actually inserted, which is not the number that qualified: the
    unique constraint silently discards pairs the other path already recorded.
    """
    match_profile = config.discovery.matching.profile_for(interest["target_type"])
    threshold = float(interest["min_score"])
    already = await interests_repo.existing_candidate_ids(interest["id"])

    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        candidate_id = str(candidate.get("id") or candidate.get("_id") or "")
        if not candidate_id or candidate_id in already:
            continue
        # An interest never matches its own profile.
        if candidate_id == interest["profile_id"]:
            continue
        vector_score = similarity.get(candidate_id)
        if vector_score is None:
            # Not indexed yet. Leave it for a later pass rather than scoring it as
            # dissimilar, which would write a wrong score the constraint then makes
            # permanent.
            continue

        cand_fields = candidate.get("fields", {}) or {}
        if not criteria_match(interest["criteria"], cand_fields):
            continue

        scored = score_pair(
            config,
            match_profile=match_profile,
            self_fields=owner_fields,
            cand_fields=cand_fields,
            vector_score=vector_score,
            hatches_by_gate=hatches_by_gate,
        )
        # A blocked or gated pair is not a match. Unlike the live API, nothing here
        # records the near miss: a stored "you were gated out" row would be a
        # durable, queryable claim about a counterpart's private fields.
        if not scored.eligible:
            continue
        if scored.score < threshold:
            continue

        # All three ids are NOT NULL columns. Coercing here and skipping on failure
        # turns a malformed id into one dropped pair with a log line, instead of an
        # insert carrying NULLs that fails the whole batch and loses the good rows
        # alongside the bad one.
        ids = {
            "interest_id": interests_repo.to_uuid(interest["id"]),
            "profile_id": interests_repo.to_uuid(interest["profile_id"]),
            "candidate_profile_id": interests_repo.to_uuid(candidate_id),
        }
        if any(v is None for v in ids.values()):
            logger.warning(
                "skipping match with an unusable id: interest=%s profile=%s candidate=%s",
                interest["id"], interest["profile_id"], candidate_id,
            )
            continue

        rows.append({
            **ids,
            "score": scored.score,
            "score_breakdown": scored.breakdown,
            "state": MATCH_STATE_NEW,
            "scorer_version": SCORER_VERSION,
            "matched_by": matched_by,
        })

    if not rows:
        return 0
    inserted = await interests_repo.record_matches(rows)
    if inserted:
        await _record_activity(interest, inserted, matched_by)
    return inserted


async def _record_activity(interest: dict[str, Any], count: int, matched_by: str) -> None:
    from app.modules.activity import service as activity

    await activity.record(
        "match.found",
        subject_type="profile",
        subject_id=interest["profile_id"],
        detail=f"{count} new match(es) for a standing interest in {interest['target_type']}",
        metadata={
            "interest_id": interest["id"],
            "target_type": interest["target_type"],
            "matches": count,
            "matched_by": matched_by,
        },
    )


# ── Path 1: an arrival ───────────────────────────────────────────────────────


async def match_arrival(config: MarketplaceConfig, profile_id: str) -> dict[str, int]:
    """Score one newly indexed profile against every interest seeking its type.

    This is ``suggested_matches`` run backwards. That function asks "given my
    profile, who matches me"; this asks "given this arrival, whose remembered need
    does it answer". Same scorer, opposite direction of iteration, and the arriving
    profile is always the *candidate* side of the pair because slot comparators and
    gates read the two sides differently.
    """
    profile = await profiles_repo.get_profile_by_id(profile_id)
    if not profile or profile.get("status") != "active":
        return {"interests": 0, "matches": 0}

    participant_type = profile.get("participant_type", "")
    interests = await interests_repo.interests_seeking(participant_type)
    if not interests:
        return {"interests": 0, "matches": 0}

    arrival_embedding = await vector_service.get_profile_embedding(profile_id)
    if arrival_embedding is None:
        # Enqueued before indexing finished. The sweep will pick it up.
        logger.info("arrival %s not indexed yet; leaving it to the sweep", profile_id)
        return {"interests": len(interests), "matches": 0}

    # Two batched queries rather than two per interest: one for the owners' vectors
    # and one for the owners themselves. A single registration must not cost a query
    # per waiting interest.
    owner_ids = [i["profile_id"] for i in interests]
    similarity = await vector_service.similarity_to_profiles(arrival_embedding, owner_ids)
    owners = await interests_repo.active_profiles_by_ids(owner_ids)

    hatches_by_gate = await _hatches_if_gated(config, [i["target_type"] for i in interests])

    arrival = dict(profile)
    arrival["id"] = profile_id
    total = 0
    for interest in interests:
        owner = owners.get(interest["profile_id"])
        if owner is None:
            continue
        owner_score = similarity.get(interest["profile_id"])
        if owner_score is None:
            continue
        total += await _score_and_record(
            config,
            interest=interest,
            owner_fields=owner.get("fields", {}) or {},
            candidates=[arrival],
            # The pair's similarity is symmetric; it is keyed by the arriving
            # profile here because _score_and_record looks candidates up by their
            # own id.
            similarity={profile_id: owner_score},
            matched_by="arrival",
            hatches_by_gate=hatches_by_gate,
        )
    return {"interests": len(interests), "matches": total}


# ── Path 2: the sweep ────────────────────────────────────────────────────────


async def sweep(config: MarketplaceConfig, *, batch: int = SWEEP_BATCH) -> dict[str, int]:
    """Re-check live interests against profiles changed since each one's cursor.

    The safety net. Every match it finds that the arrival path should have found is
    a bug somewhere else -- a dropped job, a worker restart, an index that lagged --
    and the ``matched_by`` column makes that ratio measurable instead of a guess.

    Expired interests are retired first so a closed window stops producing matches
    even if nothing else runs.
    """
    expired = await interests_repo.expire_elapsed_interests()
    # Retiring their matches is part of retiring them: a closed window must stop
    # presenting capacity that is no longer on offer, and nothing edits a profile
    # when a date passes, so revalidation would never reach these rows.
    retired = await interests_repo.retire_matches_of_dead_interests(
        dead_statuses=sorted(TERMINAL_INTEREST_STATUSES),
        live_states=[MATCH_STATE_NEW],
        state=MATCH_STATE_STALE,
    )
    due = await interests_repo.interests_due_for_sweep(batch)
    if not due:
        return {
            "expired": expired,
            "retired": retired,
            "interests": 0,
            "candidates": 0,
            "matches": 0,
        }

    hatches_by_gate = await _hatches_if_gated(config, [i["target_type"] for i in due])

    scanned = 0
    found = 0
    for interest in due:
        owner = await profiles_repo.get_profile_by_id(interest["profile_id"])
        if not owner or owner.get("status") != "active":
            # The owner is gone or suspended: stop sweeping for them, but leave the
            # row for them to resume rather than deleting their stated need.
            await interests_repo.set_interest_status(interest["id"], "paused")
            continue

        owner_embedding = await vector_service.get_profile_embedding(interest["profile_id"])
        if owner_embedding is None:
            continue

        candidates, high_water = await interests_repo.candidate_profiles_changed_since(
            participant_type=interest["target_type"],
            since=interest["last_swept_at"],
            limit=SWEEP_CANDIDATES,
        )
        if candidates:
            scanned += len(candidates)
            similarity = await vector_service.similarity_to_profiles(
                owner_embedding, [str(c["id"]) for c in candidates]
            )
            found += await _score_and_record(
                config,
                interest=interest,
                owner_fields=owner.get("fields", {}) or {},
                candidates=candidates,
                similarity=similarity,
                matched_by="sweep",
                hatches_by_gate=hatches_by_gate,
            )
        # Advance the cursor only to the newest change actually seen. Using "now"
        # here would skip any profile written while this tick was running.
        if high_water is not None:
            await interests_repo.mark_swept(interest["id"], cursor=high_water)

    return {
        "expired": expired,
        "retired": retired,
        "interests": len(due),
        "candidates": scanned,
        "matches": found,
    }


# ── Path 3: a profile was edited ─────────────────────────────────────────────


async def revalidate_profile(config: MarketplaceConfig, profile_id: str) -> dict[str, int]:
    """Re-check the matches a change to ``profile_id`` could have invalidated.

    The arrival path answers the easy half of a profile edit: an edited profile is
    re-indexed, so it is re-offered as a *candidate* to every interest watching its
    type, and a pair that now qualifies gets recorded. This function answers the
    two halves that path cannot reach.

    One, the edited profile as an interest *owner*. Its own fields are the
    ``self_fields`` of every pair it searches, and its vector is one half of every
    similarity, so an edit can newly qualify candidates already sitting in the
    table. Nothing is going to arrive to trigger a second look at those, so the
    sweep cursor is rewound and the next tick reconsiders them.

    Two, matches that were true and are not any more. An edit can push a recorded
    pair below its threshold, fail a gate it used to pass, or trip a blocker.
    Leaving the row alone is the drift this feature's whole structure exists to
    prevent: a participant clicking through to a match the live API no longer
    believes in.

    WHY A STATE CHANGE AND NOT A DELETE

    A deleted row cannot answer "why did that disappear", and if the owner was
    already notified it vanishes with no account of itself. The state moves to
    ``stale`` and the row stays.

    WHY THE TRANSITION IS SILENT

    No activity is recorded and nothing is notified, in either direction. A match
    that fails a gate it used to pass means the counterpart edited a field the
    owner cannot see; announcing the retraction would let the owner infer, from
    the timing alone, that a particular private value changed. The threshold case
    is not privacy-shaped and could safely be announced, but one quiet state is
    the narrow version, and the UI can read ``state`` whenever it wants to show
    the difference.
    """
    reset = await interests_repo.reset_sweep_cursor(profile_id)
    candidates = await interests_repo.matches_touching_profile(
        profile_id, states=list(REVALIDATE_STATES), limit=REVALIDATE_LIMIT
    )
    if not candidates:
        return {"cursors_reset": reset, "checked": 0, "retired": 0, "restored": 0}

    interests = await interests_repo.interests_by_ids(
        sorted({m["interest_id"] for m in candidates})
    )
    profile_ids = sorted(
        {m["profile_id"] for m in candidates} | {m["candidate_profile_id"] for m in candidates}
    )
    profiles = await interests_repo.active_profiles_by_ids(profile_ids)
    hatches_by_gate = await _hatches_if_gated(
        config, [i["target_type"] for i in interests.values()]
    )

    by_interest: dict[str, list[dict[str, Any]]] = {}
    for match in candidates:
        by_interest.setdefault(match["interest_id"], []).append(match)

    to_retire: list[str] = []
    to_restore: list[str] = []

    for interest_id, matches in by_interest.items():
        interest = interests.get(interest_id)
        if interest is None or interest["status"] in TERMINAL_INTEREST_STATUSES:
            # Cancelled or expired: the need behind these rows is gone. "paused" is
            # deliberately not in that set -- a suspended owner can come back, and
            # retiring their matches would quietly lose them.
            to_retire.extend(m["id"] for m in matches if m["state"] != MATCH_STATE_STALE)
            continue

        owner = profiles.get(interest["profile_id"])
        if owner is None:
            to_retire.extend(m["id"] for m in matches if m["state"] != MATCH_STATE_STALE)
            continue

        owner_embedding = await vector_service.get_profile_embedding(interest["profile_id"])
        if owner_embedding is None:
            # No vector to score against. Leave every row as it stands rather than
            # retiring matches over a transient indexing gap.
            continue

        similarity = await vector_service.similarity_to_profiles(
            owner_embedding, [m["candidate_profile_id"] for m in matches]
        )
        match_profile = config.discovery.matching.profile_for(interest["target_type"])
        threshold = float(interest["min_score"])
        owner_fields = owner.get("fields", {}) or {}

        for match in matches:
            verdict = _still_a_match(
                config,
                match_profile=match_profile,
                owner_fields=owner_fields,
                candidate=profiles.get(match["candidate_profile_id"]),
                criteria=interest["criteria"],
                vector_score=similarity.get(match["candidate_profile_id"]),
                threshold=threshold,
                hatches_by_gate=hatches_by_gate,
            )
            if verdict is None:
                continue  # unscoreable right now; leave the row untouched
            if verdict and match["state"] == MATCH_STATE_STALE:
                to_restore.append(match["id"])
            elif not verdict and match["state"] != MATCH_STATE_STALE:
                to_retire.append(match["id"])

    retired = await interests_repo.set_match_states(to_retire, MATCH_STATE_STALE)
    # A pair that qualifies again comes back rather than staying dead: without
    # this, one transient edit would permanently bury a match, and the already-
    # recorded check would stop any later pass from rediscovering it. Restoring
    # notifies nobody -- matched_at is untouched and activity is written on insert
    # only -- so a value flipping back and forth cannot become a notification
    # stream.
    restored = await interests_repo.set_match_states(to_restore, MATCH_STATE_NEW)
    if retired or restored:
        logger.info(
            "revalidated %s: %s retired, %s restored", profile_id, retired, restored
        )
    return {
        "cursors_reset": reset,
        "checked": len(candidates),
        "retired": retired,
        "restored": restored,
    }


def _still_a_match(
    config: MarketplaceConfig,
    *,
    match_profile: Any,
    owner_fields: dict[str, Any],
    candidate: dict[str, Any] | None,
    criteria: dict[str, Any],
    vector_score: float | None,
    threshold: float,
    hatches_by_gate: dict[str, list[dict[str, Any]]],
) -> bool | None:
    """Whether one recorded pair still qualifies. None means "cannot tell yet".

    The same scorer as every other path, which is the point: a pair this returns
    False for is a pair ``suggested_matches`` would also decline to return.
    """
    if candidate is None:
        return False  # deleted or no longer active
    if vector_score is None:
        return None  # vector missing; a transient gap must not retire a match
    cand_fields = candidate.get("fields", {}) or {}
    if not criteria_match(criteria, cand_fields):
        return False
    scored = score_pair(
        config,
        match_profile=match_profile,
        self_fields=owner_fields,
        cand_fields=cand_fields,
        vector_score=vector_score,
        hatches_by_gate=hatches_by_gate,
    )
    return scored.eligible and scored.score >= threshold


async def _hatches_if_gated(
    config: MarketplaceConfig, target_types: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Escape hatches, fetched once per batch and only when a gate could use them."""
    for target in set(target_types):
        profile = config.discovery.matching.profile_for(target)
        if profile is not None and profile.hard_gates:
            from app.modules.knowledge import active_escape_hatches

            return await active_escape_hatches()
    return {}
