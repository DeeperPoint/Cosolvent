"""The dedup guarantee, on a real database.

Against real Postgres on purpose. The promise that a participant is never told
about the same counterpart twice does not rest on service code -- the arrival path
and the periodic sweep are *meant* to race on the same pair, because the sweep's
whole job is catching what arrival missed. It rests on
``uq_interest_matches_interest_candidate`` and on ``ON CONFLICT DO NOTHING``.

A unit test with a mocked repository can only assert that the services call the
recorder. It cannot assert that the second concurrent writer loses quietly instead
of raising, or that the first write's ``matched_at`` survives, and those are the
two properties that actually protect the participant.

Run with:
    RUN_INTEGRATION=1 pytest tests/integration/test_standing_interest_dedup.py -s
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.core.database import close_db, connect_db, session_scope
from app.core.db_schema import interest_matches, standing_interests, table_for_collection
from app.modules.discovery import interests_repository as repo
from tests.e2e.helpers import require_mode

PARTICIPANT_TYPE = "producer"
TARGET_TYPE = "buyer"


@pytest.fixture
async def seeded():
    """One interest and one candidate profile, removed again afterwards.

    Real profile rows are needed, not invented uuids: both id columns carry a
    foreign key to profiles, and a test that skipped them would pass against a
    schema the migration does not actually create.
    """
    require_mode("RUN_INTEGRATION")
    await connect_db()

    profiles = table_for_collection("profiles")
    owner_id = uuid.uuid4()
    candidate_id = uuid.uuid4()

    async with session_scope() as session:
        for pid, ptype in ((owner_id, PARTICIPANT_TYPE), (candidate_id, TARGET_TYPE)):
            await session.execute(
                profiles.insert().values(
                    id=pid,
                    data={
                        "participant_type": ptype,
                        "status": "active",
                        "user_id": str(uuid.uuid4()),
                        "fields": {"country": "Canada"},
                    },
                )
            )
        await session.commit()

    interest = await repo.create_interest(
        profile_id=str(owner_id),
        participant_type=PARTICIPANT_TYPE,
        target_type=TARGET_TYPE,
    )
    assert interest is not None

    yield {"interest": interest, "owner_id": owner_id, "candidate_id": candidate_id}

    async with session_scope() as session:
        # interest_matches and standing_interests both cascade from profiles.
        await session.execute(profiles.delete().where(profiles.c.id.in_([owner_id, candidate_id])))
        await session.commit()
    await close_db()


def _row(interest: dict, owner_id: uuid.UUID, candidate_id: uuid.UUID, *, by: str, score: float):
    return {
        "interest_id": repo.to_uuid(interest["id"]),
        "profile_id": owner_id,
        "candidate_profile_id": candidate_id,
        "score": score,
        "score_breakdown": {"vector": score},
        "state": "new",
        "scorer_version": "1",
        "matched_by": by,
    }


@pytest.mark.integration
async def test_the_same_pair_recorded_twice_inserts_once(seeded):
    interest, owner_id, candidate_id = (
        seeded["interest"], seeded["owner_id"], seeded["candidate_id"]
    )

    first = await repo.record_matches(
        [_row(interest, owner_id, candidate_id, by="arrival", score=0.80)]
    )
    second = await repo.record_matches(
        [_row(interest, owner_id, candidate_id, by="sweep", score=0.80)]
    )

    assert first == 1
    # Not an error, and not a second row: the sweep re-finding what arrival already
    # recorded has to be free, or the safety net cannot be allowed to be redundant.
    assert second == 0

    rows = await repo.list_matches_for_profile(str(owner_id))
    assert len(rows) == 1
    # First writer wins: matched_at should say when the match became true, not when
    # a later pass happened to re-notice it.
    assert rows[0]["matched_by"] == "arrival"


@pytest.mark.integration
async def test_concurrent_writers_still_insert_once(seeded):
    """The race the unique constraint exists for, actually run concurrently."""
    interest, owner_id, candidate_id = (
        seeded["interest"], seeded["owner_id"], seeded["candidate_id"]
    )

    results = await asyncio.gather(
        repo.record_matches([_row(interest, owner_id, candidate_id, by="arrival", score=0.8)]),
        repo.record_matches([_row(interest, owner_id, candidate_id, by="sweep", score=0.8)]),
        return_exceptions=True,
    )

    for r in results:
        assert not isinstance(r, Exception), f"a concurrent writer raised: {r!r}"
    assert sum(results) == 1, f"expected exactly one insert across both writers, got {results}"

    rows = await repo.list_matches_for_profile(str(owner_id))
    assert len(rows) == 1


@pytest.mark.integration
async def test_a_batch_keeps_its_new_rows_when_one_pair_is_a_duplicate(seeded):
    """ON CONFLICT DO NOTHING applies per row, not per statement: a duplicate in the
    middle of a batch must not discard the pairs around it."""
    interest, owner_id, candidate_id = (
        seeded["interest"], seeded["owner_id"], seeded["candidate_id"]
    )
    profiles = table_for_collection("profiles")
    extra_id = uuid.uuid4()
    async with session_scope() as session:
        await session.execute(
            profiles.insert().values(
                id=extra_id,
                data={"participant_type": TARGET_TYPE, "status": "active",
                      "user_id": str(uuid.uuid4()), "fields": {"country": "Canada"}},
            )
        )
        await session.commit()

    try:
        await repo.record_matches(
            [_row(interest, owner_id, candidate_id, by="arrival", score=0.8)]
        )
        inserted = await repo.record_matches([
            _row(interest, owner_id, candidate_id, by="sweep", score=0.8),   # duplicate
            _row(interest, owner_id, extra_id, by="sweep", score=0.7),       # new
        ])
        assert inserted == 1
        rows = await repo.list_matches_for_profile(str(owner_id))
        assert {r["candidate_profile_id"] for r in rows} == {str(candidate_id), str(extra_id)}
    finally:
        async with session_scope() as session:
            await session.execute(profiles.delete().where(profiles.c.id == extra_id))
            await session.commit()


@pytest.mark.integration
async def test_deleting_a_profile_takes_its_matches_with_it(seeded):
    """The cascade, verified rather than assumed. A match naming a profile that no
    longer exists is a dangling claim about somebody."""
    interest, owner_id, candidate_id = (
        seeded["interest"], seeded["owner_id"], seeded["candidate_id"]
    )
    await repo.record_matches([_row(interest, owner_id, candidate_id, by="arrival", score=0.8)])

    profiles = table_for_collection("profiles")
    async with session_scope() as session:
        await session.execute(profiles.delete().where(profiles.c.id == candidate_id))
        await session.commit()

    async with session_scope() as session:
        remaining = (
            await session.execute(
                select(interest_matches).where(
                    interest_matches.c.candidate_profile_id == candidate_id
                )
            )
        ).all()
    assert remaining == []


@pytest.mark.integration
async def test_an_elapsed_window_stops_matching(seeded):
    """``expires_at`` is the availability bound the whole design rests on, so a
    lapsed interest must drop out of both the arrival lookup and the sweep batch."""
    from datetime import datetime, timedelta, timezone

    interest = seeded["interest"]
    async with session_scope() as session:
        await session.execute(
            standing_interests.update()
            .where(standing_interests.c.id == repo.to_uuid(interest["id"]))
            .values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
        )
        await session.commit()

    seeking = await repo.interests_seeking(TARGET_TYPE)
    assert interest["id"] not in {i["id"] for i in seeking}

    due = await repo.interests_due_for_sweep(100)
    assert interest["id"] not in {i["id"] for i in due}

    # And the sweep's own retirement pass flips it, so it stops being scanned at all.
    assert await repo.expire_elapsed_interests() >= 1
    refreshed = await repo.get_interest(interest["id"])
    assert refreshed is not None and refreshed["status"] == "expired"
