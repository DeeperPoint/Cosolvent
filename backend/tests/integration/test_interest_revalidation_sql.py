"""The revalidation queries, on a real database.

These four statements are the ones a mocked repository cannot check: an OR across
two indexed columns, a state allowlist, an UPDATE driven by a subquery over
another table, and a NOT IN exclusion. Each is easy to write in a way that passes
a unit test and selects the wrong rows in Postgres -- fetching both roles of a
profile, or none, or every row in the table.

Run with:
    RUN_INTEGRATION=1 pytest tests/integration/test_interest_revalidation_sql.py -s
"""

from __future__ import annotations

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
async def world():
    """Two owners with an interest each, and two shared candidates.

    Two of everything on purpose: a query that ignores its WHERE clause and
    returns the whole table passes against one row and fails here.
    """
    require_mode("RUN_INTEGRATION")
    await connect_db()

    profiles = table_for_collection("profiles")
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    cand_x, cand_y = uuid.uuid4(), uuid.uuid4()

    async with session_scope() as session:
        for pid, ptype in (
            (owner_a, PARTICIPANT_TYPE), (owner_b, PARTICIPANT_TYPE),
            (cand_x, TARGET_TYPE), (cand_y, TARGET_TYPE),
        ):
            await session.execute(
                profiles.insert().values(
                    id=pid,
                    data={
                        "participant_type": ptype, "status": "active",
                        "user_id": str(uuid.uuid4()), "fields": {"country": "Canada"},
                    },
                )
            )
        await session.commit()

    interest_a = await repo.create_interest(
        profile_id=str(owner_a), participant_type=PARTICIPANT_TYPE,
        target_type=TARGET_TYPE,
    )
    interest_b = await repo.create_interest(
        profile_id=str(owner_b), participant_type=PARTICIPANT_TYPE,
        target_type=TARGET_TYPE,
    )
    assert interest_a is not None and interest_b is not None

    def row(interest, owner, candidate, *, state="new"):
        return {
            "interest_id": repo.to_uuid(interest["id"]),
            "profile_id": owner,
            "candidate_profile_id": candidate,
            "score": 0.8,
            "score_breakdown": {},
            "state": state,
            "scorer_version": "1",
            "matched_by": "arrival",
        }

    await repo.record_matches([
        row(interest_a, owner_a, cand_x),
        row(interest_a, owner_a, cand_y),
        row(interest_b, owner_b, cand_x),
    ])

    yield {
        "interest_a": interest_a, "interest_b": interest_b,
        "owner_a": owner_a, "owner_b": owner_b,
        "cand_x": cand_x, "cand_y": cand_y, "row": row,
    }

    async with session_scope() as session:
        await session.execute(
            profiles.delete().where(profiles.c.id.in_([owner_a, owner_b, cand_x, cand_y]))
        )
        await session.commit()
    await close_db()


# ── matches_touching_profile ─────────────────────────────────────────────────


@pytest.mark.integration
async def test_a_candidate_fetches_every_interest_that_matched_it(world):
    """cand_x sits under two different owners' interests. A profile edit has to
    reach both, or one owner keeps a match the other has had retracted."""
    found = await repo.matches_touching_profile(
        str(world["cand_x"]), states=["new", "stale"], limit=50
    )
    assert len(found) == 2
    assert {m["profile_id"] for m in found} == {
        str(world["owner_a"]), str(world["owner_b"])
    }


@pytest.mark.integration
async def test_an_owner_fetches_its_own_matches_in_the_other_role(world):
    """The same function has to answer for a profile that holds the interest, not
    only for one that was matched -- an owner's own fields are the self_fields of
    every pair it searches."""
    found = await repo.matches_touching_profile(
        str(world["owner_a"]), states=["new", "stale"], limit=50
    )
    assert len(found) == 2
    assert {m["candidate_profile_id"] for m in found} == {
        str(world["cand_x"]), str(world["cand_y"])
    }


@pytest.mark.integration
async def test_a_state_outside_the_allowlist_is_never_fetched(world):
    """The "never retract a match somebody has acted on" rule, enforced by the
    query rather than by service code remembering to check."""
    found = await repo.matches_touching_profile(
        str(world["cand_x"]), states=["new", "stale"], limit=50
    )
    await repo.set_match_states([found[0]["id"]], "linked")

    again = await repo.matches_touching_profile(
        str(world["cand_x"]), states=["new", "stale"], limit=50
    )
    assert len(again) == 1
    assert found[0]["id"] not in {m["id"] for m in again}


@pytest.mark.integration
async def test_an_empty_allowlist_fetches_nothing_rather_than_everything(world):
    assert await repo.matches_touching_profile(
        str(world["cand_x"]), states=[], limit=50
    ) == []


@pytest.mark.integration
async def test_an_unparseable_id_fetches_nothing(world):
    assert await repo.matches_touching_profile(
        "not-a-uuid", states=["new"], limit=50
    ) == []


# ── set_match_states ─────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_a_bulk_transition_moves_only_the_named_rows(world):
    mine = await repo.matches_touching_profile(
        str(world["owner_a"]), states=["new"], limit=50
    )
    moved = await repo.set_match_states([m["id"] for m in mine], "stale")
    assert moved == 2

    # owner_b's row shares a candidate with owner_a's and must be untouched.
    theirs = await repo.matches_touching_profile(
        str(world["owner_b"]), states=["new"], limit=50
    )
    assert len(theirs) == 1


@pytest.mark.integration
async def test_a_bulk_transition_with_no_ids_is_a_no_op(world):
    assert await repo.set_match_states([], "stale") == 0


# ── the default listing excludes retired rows ────────────────────────────────


@pytest.mark.integration
async def test_a_retired_match_leaves_the_default_listing_but_stays_fetchable(world):
    owner_a = str(world["owner_a"])
    live = await repo.list_matches_for_profile(owner_a, exclude_states=["stale"])
    assert len(live) == 2

    await repo.set_match_states([live[0]["id"]], "stale")

    after = await repo.list_matches_for_profile(owner_a, exclude_states=["stale"])
    assert len(after) == 1
    # Kept, not deleted: "why did that disappear" stays answerable.
    retired = await repo.list_matches_for_profile(owner_a, states=["stale"])
    assert len(retired) == 1
    assert retired[0]["id"] == live[0]["id"]


# ── retire_matches_of_dead_interests ─────────────────────────────────────────


@pytest.mark.integration
async def test_only_a_dead_interests_matches_are_retired(world):
    """The subquery is the risk here: a join written loosely retires every match
    in the table the moment any one interest expires."""
    await repo.set_interest_status(world["interest_a"]["id"], "expired")

    retired = await repo.retire_matches_of_dead_interests(
        dead_statuses=["cancelled", "expired"], live_states=["new"], state="stale",
    )
    assert retired == 2

    still_live = await repo.list_matches_for_profile(
        str(world["owner_b"]), exclude_states=["stale"]
    )
    assert len(still_live) == 1


@pytest.mark.integration
async def test_retiring_is_idempotent_across_ticks(world):
    """The sweep runs this every fifteen minutes and it almost always matches
    nothing; a second tick must not rewrite rows it already retired."""
    await repo.set_interest_status(world["interest_a"]["id"], "cancelled")

    first = await repo.retire_matches_of_dead_interests(
        dead_statuses=["cancelled"], live_states=["new"], state="stale",
    )
    second = await repo.retire_matches_of_dead_interests(
        dead_statuses=["cancelled"], live_states=["new"], state="stale",
    )
    assert first == 2
    assert second == 0


@pytest.mark.integration
async def test_a_live_interest_keeps_its_matches(world):
    retired = await repo.retire_matches_of_dead_interests(
        dead_statuses=["cancelled", "expired"], live_states=["new"], state="stale",
    )
    assert retired == 0


# ── reset_sweep_cursor ───────────────────────────────────────────────────────


@pytest.mark.integration
async def test_rewinding_clears_only_this_profiles_cursors(world):
    now_a = await repo.interests_due_for_sweep(10)
    assert len(now_a) >= 2

    cursor = max(i["created_at"] for i in now_a)
    await repo.mark_swept(world["interest_a"]["id"], cursor=cursor)
    await repo.mark_swept(world["interest_b"]["id"], cursor=cursor)

    reset = await repo.reset_sweep_cursor(str(world["owner_a"]))
    assert reset == 1

    async with session_scope() as session:
        rows = (await session.execute(
            select(standing_interests.c.id, standing_interests.c.last_swept_at)
            .where(standing_interests.c.id.in_([
                repo.to_uuid(world["interest_a"]["id"]),
                repo.to_uuid(world["interest_b"]["id"]),
            ]))
        )).all()
    by_id = {str(r.id): r.last_swept_at for r in rows}
    assert by_id[world["interest_a"]["id"]] is None
    assert by_id[world["interest_b"]["id"]] is not None


@pytest.mark.integration
async def test_rewinding_an_already_null_cursor_writes_nothing(world):
    """A freshly created interest has no cursor. Counting it as reset would make
    every immaterial-looking edit look like it did work."""
    assert await repo.reset_sweep_cursor(str(world["owner_a"])) == 0


@pytest.mark.integration
async def test_rewinding_skips_an_interest_that_is_not_active(world):
    cursor = (await repo.interests_due_for_sweep(10))[0]["created_at"]
    await repo.mark_swept(world["interest_a"]["id"], cursor=cursor)
    await repo.set_interest_status(world["interest_a"]["id"], "cancelled")

    assert await repo.reset_sweep_cursor(str(world["owner_a"])) == 0


# ── interests_by_ids ─────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_several_interests_come_back_keyed_by_id(world):
    fetched = await repo.interests_by_ids([
        world["interest_a"]["id"], world["interest_b"]["id"], str(uuid.uuid4()),
    ])
    assert set(fetched) == {world["interest_a"]["id"], world["interest_b"]["id"]}
    assert fetched[world["interest_a"]["id"]]["profile_id"] == str(world["owner_a"])


@pytest.mark.integration
async def test_interests_by_ids_tolerates_unparseable_ids(world):
    assert await repo.interests_by_ids(["not-a-uuid"]) == {}
    assert await repo.interests_by_ids([]) == {}


# ── the cascade still holds for the new rows ─────────────────────────────────


@pytest.mark.integration
async def test_deleting_a_candidate_removes_the_matches_that_named_it(world):
    profiles = table_for_collection("profiles")
    async with session_scope() as session:
        await session.execute(profiles.delete().where(profiles.c.id == world["cand_x"]))
        await session.commit()

    async with session_scope() as session:
        remaining = (await session.execute(
            select(interest_matches.c.id).where(
                interest_matches.c.candidate_profile_id == world["cand_x"]
            )
        )).all()
    assert remaining == []
