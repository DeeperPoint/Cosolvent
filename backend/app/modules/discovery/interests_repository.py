"""Data access for standing interests and their durable matches.

Kept apart from ``discovery/repository.py`` because that module speaks the
Mongo-shaped ``get_collection`` interface over the JSONB document tables, while
these two are ordinary relational tables with real columns and constraints. Mixing
the two idioms in one file hides which calls can use an index.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.database import session_scope
from app.core.db_schema import interest_matches, standing_interests, table_for_collection

logger = logging.getLogger("cosolvent.interests")


def to_uuid(value: Any) -> uuid.UUID | None:
    """Public: discovery/interests.py coerces ids with this before building rows."""
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row_to_interest(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "profile_id": str(row.profile_id),
        "participant_type": row.participant_type,
        "target_type": row.target_type,
        "criteria": row.criteria or {},
        "min_score": float(row.min_score),
        "status": row.status,
        "expires_at": row.expires_at,
        "last_swept_at": row.last_swept_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _row_to_match(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "interest_id": str(row.interest_id),
        "profile_id": str(row.profile_id),
        "candidate_profile_id": str(row.candidate_profile_id),
        "score": float(row.score),
        "score_breakdown": row.score_breakdown or {},
        "state": row.state,
        "scorer_version": row.scorer_version,
        "matched_by": row.matched_by,
        "matched_at": row.matched_at,
    }


# ── Interests ────────────────────────────────────────────────────────────────


async def create_interest(
    *,
    profile_id: str,
    participant_type: str,
    target_type: str,
    criteria: dict[str, Any] | None = None,
    min_score: float = 0.0,
    expires_at: datetime | None = None,
) -> dict[str, Any] | None:
    profile_uuid = to_uuid(profile_id)
    if profile_uuid is None:
        return None
    async with session_scope() as session:
        result = await session.execute(
            pg_insert(standing_interests)
            .values(
                profile_id=profile_uuid,
                participant_type=participant_type,
                target_type=target_type,
                criteria=criteria or {},
                min_score=float(min_score),
                expires_at=expires_at,
            )
            .returning(standing_interests)
        )
        row = result.first()
        await session.commit()
        return _row_to_interest(row) if row else None


async def get_interest(interest_id: str) -> dict[str, Any] | None:
    interest_uuid = to_uuid(interest_id)
    if interest_uuid is None:
        return None
    async with session_scope() as session:
        result = await session.execute(
            select(standing_interests).where(standing_interests.c.id == interest_uuid)
        )
        row = result.first()
        return _row_to_interest(row) if row else None


async def list_interests_for_profile(
    profile_id: str, *, status: str | None = "active"
) -> list[dict[str, Any]]:
    profile_uuid = to_uuid(profile_id)
    if profile_uuid is None:
        return []
    stmt = select(standing_interests).where(standing_interests.c.profile_id == profile_uuid)
    if status:
        stmt = stmt.where(standing_interests.c.status == status)
    async with session_scope() as session:
        result = await session.execute(stmt.order_by(standing_interests.c.created_at.desc()))
        return [_row_to_interest(r) for r in result.all()]


def _live(now: datetime) -> Any:
    """Active, and not past its availability bound.

    An interest whose window has closed must stop matching even before the sweep
    gets round to marking it expired, otherwise a worker outage turns into
    notifications for capacity that is no longer on offer.
    """
    return and_(
        standing_interests.c.status == "active",
        or_(standing_interests.c.expires_at.is_(None), standing_interests.c.expires_at > now),
    )


async def interests_seeking(target_type: str) -> list[dict[str, Any]]:
    """Every live interest an arriving profile of ``target_type`` could satisfy."""
    async with session_scope() as session:
        result = await session.execute(
            select(standing_interests)
            .where(standing_interests.c.target_type == target_type)
            .where(_live(_now()))
        )
        return [_row_to_interest(r) for r in result.all()]


async def interests_due_for_sweep(limit: int) -> list[dict[str, Any]]:
    """A batch of live interests, least recently swept first.

    NULLS FIRST so an interest created since the last sweep is picked up before
    ones already caught up, and ordering by the cursor means a backlog drains in
    order rather than letting a busy interest starve the rest.
    """
    async with session_scope() as session:
        result = await session.execute(
            select(standing_interests)
            .where(_live(_now()))
            .order_by(standing_interests.c.last_swept_at.asc().nullsfirst())
            .limit(limit)
        )
        return [_row_to_interest(r) for r in result.all()]


async def mark_swept(interest_id: str, *, cursor: datetime) -> None:
    interest_uuid = to_uuid(interest_id)
    if interest_uuid is None:
        return
    async with session_scope() as session:
        await session.execute(
            update(standing_interests)
            .where(standing_interests.c.id == interest_uuid)
            .values(last_swept_at=cursor, updated_at=_now())
        )
        await session.commit()


async def set_interest_status(interest_id: str, status: str) -> bool:
    interest_uuid = to_uuid(interest_id)
    if interest_uuid is None:
        return False
    async with session_scope() as session:
        result = await session.execute(
            update(standing_interests)
            .where(standing_interests.c.id == interest_uuid)
            .values(status=status, updated_at=_now())
        )
        await session.commit()
        return bool(getattr(result, "rowcount", 0))  # an UPDATE result carries rowcount


async def expire_elapsed_interests() -> int:
    """Flip interests whose availability window has closed. Returns the count."""
    now = _now()
    async with session_scope() as session:
        result = await session.execute(
            update(standing_interests)
            .where(standing_interests.c.status == "active")
            .where(standing_interests.c.expires_at.is_not(None))
            .where(standing_interests.c.expires_at <= now)
            .values(status="expired", updated_at=now)
        )
        await session.commit()
        return int(getattr(result, "rowcount", 0) or 0)


# ── Matches ──────────────────────────────────────────────────────────────────


async def record_matches(rows: list[dict[str, Any]]) -> int:
    """Insert scored pairs, ignoring any already recorded. Returns rows inserted.

    ``ON CONFLICT DO NOTHING`` against uq_interest_matches_interest_candidate is
    what makes the arrival path and the sweep safe to race: whichever gets there
    second writes nothing and the participant is told once. A first-writer-wins
    rule is also the right semantics here -- ``matched_at`` should be when the
    match became true, not when a later pass happened to re-notice it.
    """
    if not rows:
        return 0
    async with session_scope() as session:
        result = await session.execute(
            pg_insert(interest_matches)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_interest_matches_interest_candidate")
            .returning(interest_matches.c.id)
        )
        inserted = len(result.all())
        await session.commit()
        return inserted


async def list_matches_for_profile(
    profile_id: str,
    *,
    states: list[str] | None = None,
    exclude_states: list[str] | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Matches recorded for one profile's interests, newest first.

    ``exclude_states`` is how a retired match stays out of the default listing
    while remaining fetchable by asking for it explicitly. An exclusion rather
    than an allowlist here, unlike revalidation: for *display*, a state added
    later should appear by default, whereas for *retraction* it should be left
    alone by default. Both defaults are the cautious one for what they govern.
    """
    profile_uuid = to_uuid(profile_id)
    if profile_uuid is None:
        return []
    stmt = select(interest_matches).where(interest_matches.c.profile_id == profile_uuid)
    if states:
        stmt = stmt.where(interest_matches.c.state.in_(states))
    elif exclude_states:
        stmt = stmt.where(interest_matches.c.state.notin_(exclude_states))
    async with session_scope() as session:
        result = await session.execute(
            stmt.order_by(interest_matches.c.matched_at.desc()).limit(max(1, min(limit, 200)))
        )
        return [_row_to_match(r) for r in result.all()]


async def existing_candidate_ids(interest_id: str) -> set[str]:
    """Candidates already recorded for this interest, so a pass can skip scoring
    them at all rather than scoring them and relying on the constraint to discard
    the write. The constraint is still the guarantee; this is the cost saving."""
    interest_uuid = to_uuid(interest_id)
    if interest_uuid is None:
        return set()
    async with session_scope() as session:
        result = await session.execute(
            select(interest_matches.c.candidate_profile_id).where(
                interest_matches.c.interest_id == interest_uuid
            )
        )
        return {str(r.candidate_profile_id) for r in result.all()}


async def set_match_state(match_id: str, state: str) -> bool:
    match_uuid = to_uuid(match_id)
    if match_uuid is None:
        return False
    async with session_scope() as session:
        result = await session.execute(
            update(interest_matches)
            .where(interest_matches.c.id == match_uuid)
            .values(state=state, updated_at=_now())
        )
        await session.commit()
        return bool(getattr(result, "rowcount", 0))  # an UPDATE result carries rowcount


async def set_match_states(match_ids: list[str], state: str) -> int:
    """Move several matches to one state in a single statement. Returns the count.

    Revalidation decides a whole batch at once; updating row by row would make a
    profile edit cost a round trip per affected match.
    """
    uuids = [u for u in (to_uuid(m) for m in match_ids) if u is not None]
    if not uuids:
        return 0
    async with session_scope() as session:
        result = await session.execute(
            update(interest_matches)
            .where(interest_matches.c.id.in_(uuids))
            .values(state=state, updated_at=_now())
        )
        await session.commit()
        return int(getattr(result, "rowcount", 0) or 0)


async def retire_matches_of_dead_interests(
    *, dead_statuses: list[str], live_states: list[str], state: str
) -> int:
    """Retire matches whose interest is cancelled or expired. Returns the count.

    An expiring interest is the plainest case of a match that was true and is not
    any more: the window the owner stated has closed, so capacity that is no longer
    on offer must stop being presented as available. ``expire_elapsed_interests``
    flips the interest itself; without this its matches would sit at ``new``
    indefinitely, because revalidation only runs when a *profile* is edited and
    nothing about an elapsed window edits one.

    One statement with a subquery rather than a read followed by writes: the sweep
    runs this every tick and it almost always matches nothing.
    """
    if not dead_statuses or not live_states:
        return 0
    dead = select(standing_interests.c.id).where(
        standing_interests.c.status.in_(dead_statuses)
    )
    async with session_scope() as session:
        result = await session.execute(
            update(interest_matches)
            .where(interest_matches.c.interest_id.in_(dead))
            .where(interest_matches.c.state.in_(live_states))
            .values(state=state, updated_at=_now())
        )
        await session.commit()
        return int(getattr(result, "rowcount", 0) or 0)


async def matches_touching_profile(
    profile_id: str, *, states: list[str], limit: int
) -> list[dict[str, Any]]:
    """Recorded matches a change to ``profile_id`` could invalidate.

    Both roles, because a profile sits on both sides of the scorer: rows where it
    is the interest owner (its fields are ``self_fields``, and its vector is one
    half of every similarity) and rows where it is the candidate. Both predicates
    are indexed -- ix_interest_matches_profile_recent and
    ix_interest_matches_candidate.

    ``states`` is an allowlist rather than a list of states to skip. A state this
    module has never heard of is therefore left alone by default, which is the
    safe direction: a later feature that marks a match as acted on does not have
    to remember to come back here and exclude itself.
    """
    profile_uuid = to_uuid(profile_id)
    if profile_uuid is None or not states:
        return []
    async with session_scope() as session:
        result = await session.execute(
            select(interest_matches)
            .where(
                or_(
                    interest_matches.c.profile_id == profile_uuid,
                    interest_matches.c.candidate_profile_id == profile_uuid,
                )
            )
            .where(interest_matches.c.state.in_(states))
            .order_by(interest_matches.c.matched_at.desc())
            .limit(max(1, limit))
        )
        return [_row_to_match(r) for r in result.all()]


async def reset_sweep_cursor(profile_id: str) -> int:
    """Rewind a profile's own live interests so the next sweep re-examines everything.

    The arrival path only considers profiles that arrive *after* an edit. When the
    edited profile is the one holding the interest, the candidates that matter are
    ones already in the table that it previously scored too low or failed a gate
    against -- nothing is going to arrive to trigger a second look at them.
    Clearing the cursor makes the next tick reconsider them, which is cheaper and
    far less code than a second traversal that does the same thing immediately.
    """
    profile_uuid = to_uuid(profile_id)
    if profile_uuid is None:
        return 0
    async with session_scope() as session:
        result = await session.execute(
            update(standing_interests)
            .where(standing_interests.c.profile_id == profile_uuid)
            .where(standing_interests.c.status == "active")
            .where(standing_interests.c.last_swept_at.is_not(None))
            .values(last_swept_at=None, updated_at=_now())
        )
        await session.commit()
        return int(getattr(result, "rowcount", 0) or 0)


async def interests_by_ids(interest_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Several interests in one query, keyed by id, for revalidating a batch."""
    uuids = [u for u in (to_uuid(i) for i in interest_ids) if u is not None]
    if not uuids:
        return {}
    async with session_scope() as session:
        result = await session.execute(
            select(standing_interests).where(standing_interests.c.id.in_(uuids))
        )
        return {str(r.id): _row_to_interest(r) for r in result.all()}


# ── Candidate selection ──────────────────────────────────────────────────────


async def candidate_profiles_changed_since(
    *, participant_type: str, since: datetime | None, limit: int
) -> tuple[list[dict[str, Any]], datetime | None]:
    """Active profiles of a type touched since ``since``, oldest change first.

    Returns the profiles and the high-water mark to store as the next cursor. The
    cursor is the newest ``updated_at`` actually seen rather than "now", so a
    profile written while the sweep was running is not skipped by a cursor that
    jumped past it.
    """
    profiles = table_for_collection("profiles")
    stmt = (
        select(profiles.c.id, profiles.c.data, profiles.c.updated_at)
        .where(profiles.c.data["status"].astext == "active")
        .where(profiles.c.data["participant_type"].astext == participant_type)
    )
    if since is not None:
        stmt = stmt.where(profiles.c.updated_at > since)
    async with session_scope() as session:
        result = await session.execute(
            stmt.order_by(profiles.c.updated_at.asc()).limit(max(1, limit))
        )
        rows = result.all()
    out: list[dict[str, Any]] = []
    high_water: datetime | None = since
    for row in rows:
        data = dict(row.data or {})
        data["id"] = str(row.id)
        data["_id"] = str(row.id)
        out.append(data)
        if row.updated_at is not None and (high_water is None or row.updated_at > high_water):
            high_water = row.updated_at
    return out, high_water


async def active_profiles_by_ids(profile_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Active profiles for a set of ids, in one query.

    The arrival path needs the owner of every interest watching the arriving type.
    Fetching them one at a time makes a single registration cost one query per
    waiting interest, which is the kind of thing that looks fine with ten
    participants and falls over with a thousand.

    Inactive and missing profiles are simply absent from the result, so the caller
    skips them without a second check.
    """
    uuids = [u for u in (to_uuid(pid) for pid in profile_ids) if u is not None]
    if not uuids:
        return {}
    profiles = table_for_collection("profiles")
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(profiles.c.id, profiles.c.data)
                .where(profiles.c.id.in_(uuids))
                .where(profiles.c.data["status"].astext == "active")
            )
        ).all()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        data = dict(row.data or {})
        data["id"] = str(row.id)
        data["_id"] = str(row.id)
        out[str(row.id)] = data
    return out


async def count_open_interests() -> int:
    async with session_scope() as session:
        result = await session.execute(
            select(func.count()).select_from(standing_interests).where(_live(_now()))
        )
        return int(result.scalar() or 0)
