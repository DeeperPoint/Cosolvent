"""How a profile edit reaches the matcher, and what suppresses that.

Three joins are worth pinning because each one is a place a later change could
silently stop deferred matching without failing anything else: the materiality
verdict reaching the indexing task, the indexing task fanning out to both matching
tasks, and a retired match staying out of the default listing.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.marketplace_config import load_marketplace_config
from app.modules.discovery import interests
from app.workers import profile_indexing, standing_interests

FIXTURES = Path(__file__).parent.parent / "test_config"


def _config():
    return load_marketplace_config(FIXTURES / "agriculture.yaml")


def _profile() -> dict:
    return {
        "_id": "p-1", "id": "p-1", "user_id": "u-1",
        "participant_type": "producer", "status": "active",
        "fields": {"country": "Canada"},
    }


def _index_patches(enqueue: AsyncMock):
    return (
        patch("app.modules.profiles.repository.get_profile_by_id",
              new=AsyncMock(return_value=_profile())),
        patch("app.modules.discovery.indexer.index_profile", new=AsyncMock()),
        patch("app.core.queue.enqueue_job", new=enqueue),
        patch("app.core.marketplace_config.get_marketplace_config",
              return_value=_config()),
    )


async def _run_index(profile_id: str, **kw) -> AsyncMock:
    enqueue = AsyncMock(return_value=True)
    patches = _index_patches(enqueue)
    for p in patches:
        p.start()
    try:
        await profile_indexing.index_profile_task({}, profile_id, **kw)
    finally:
        for p in patches:
            p.stop()
    return enqueue


# ── the indexing fan-out ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_material_edit_enqueues_both_matching_tasks():
    """Two jobs rather than one so neither can fail the other: a revalidation that
    throws must not cost the edit its new matches."""
    enqueue = await _run_index("p-1")
    queued = [c.args[0] for c in enqueue.await_args_list]
    assert "app.workers.standing_interests.match_on_arrival_task" in queued
    assert "app.workers.standing_interests.revalidate_profile_task" in queued


@pytest.mark.asyncio
async def test_an_immaterial_edit_enqueues_neither():
    enqueue = await _run_index("p-1", rematch=False)
    assert enqueue.await_count == 0


@pytest.mark.asyncio
async def test_an_immaterial_edit_still_re_embeds_the_profile():
    """Suppressing the embedding would be an optimisation on the path that has to
    stay correct, and it costs one call."""
    enqueue = AsyncMock(return_value=True)
    index = AsyncMock()
    with patch("app.modules.profiles.repository.get_profile_by_id",
               new=AsyncMock(return_value=_profile())), \
         patch("app.modules.discovery.indexer.index_profile", new=index), \
         patch("app.core.queue.enqueue_job", new=enqueue), \
         patch("app.core.marketplace_config.get_marketplace_config",
               return_value=_config()):
        await profile_indexing.index_profile_task({}, "p-1", rematch=False)

    index.assert_awaited_once()


@pytest.mark.asyncio
async def test_rematch_defaults_to_true_for_jobs_queued_without_it():
    """A job already on the queue from before this argument existed carries one
    positional argument. It must still match, not silently stop."""
    enqueue = await _run_index("p-1")
    assert enqueue.await_count == 2


@pytest.mark.asyncio
async def test_a_missing_profile_indexes_nothing_and_enqueues_nothing():
    enqueue = AsyncMock(return_value=True)
    index = AsyncMock()
    with patch("app.modules.profiles.repository.get_profile_by_id",
               new=AsyncMock(return_value=None)), \
         patch("app.modules.discovery.indexer.index_profile", new=index), \
         patch("app.core.queue.enqueue_job", new=enqueue), \
         patch("app.core.marketplace_config.get_marketplace_config",
               return_value=_config()):
        await profile_indexing.index_profile_task({}, "gone")

    index.assert_not_awaited()
    assert enqueue.await_count == 0


# ── the service's materiality verdict ────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_immaterial_field_edit_queues_a_suppressed_reindex():
    """End to end from the service: editing a field no scorer reads still
    re-indexes, with the matching pass turned off."""
    from app.modules.profiles import service as profiles_service

    config = _config()
    before = {"country": "Canada", "farm_name": "North Ridge",
              "primary_crops": ["Wheat"]}
    enqueue = AsyncMock(return_value=True)

    with patch.object(profiles_service.repo, "get_profile_by_id", new=AsyncMock(
            return_value={"_id": "p-1", "user_id": "u-1",
                          "participant_type": "producer", "fields": before})), \
         patch.object(profiles_service.repo, "update_profile", new=AsyncMock(
            return_value={"_id": "p-1", "user_id": "u-1",
                          "participant_type": "producer", "fields": before,
                          "status": "active"})), \
         patch.object(profiles_service, "enqueue_job", new=enqueue):
        await profiles_service.update_profile(
            "p-1", {"_id": "u-1"}, dict(before), config
        )

    assert enqueue.await_count == 1
    assert enqueue.await_args.args[0] == "app.workers.profile_indexing.index_profile_task"
    assert enqueue.await_args.args[2] is False  # rematch


@pytest.mark.asyncio
async def test_a_material_field_edit_queues_a_reindex_that_rematches():
    from app.modules.profiles import service as profiles_service

    config = _config()
    before = {"country": "Canada", "farm_name": "North Ridge",
              "primary_crops": ["Wheat"]}
    after = {"country": "Kenya", "farm_name": "North Ridge",
             "primary_crops": ["Wheat"]}
    enqueue = AsyncMock(return_value=True)

    with patch.object(profiles_service.repo, "get_profile_by_id", new=AsyncMock(
            return_value={"_id": "p-1", "user_id": "u-1",
                          "participant_type": "producer", "fields": before})), \
         patch.object(profiles_service.repo, "update_profile", new=AsyncMock(
            return_value={"_id": "p-1", "user_id": "u-1",
                          "participant_type": "producer", "fields": after,
                          "status": "active"})), \
         patch.object(profiles_service, "enqueue_job", new=enqueue):
        await profiles_service.update_profile("p-1", {"_id": "u-1"}, after, config)

    assert enqueue.await_args.args[2] is True  # rematch


# ── retired matches stay out of the default listing ──────────────────────────


@pytest.mark.asyncio
async def test_the_default_listing_excludes_retired_matches():
    """Before retraction existed every row was "new", so an unfiltered listing was
    the same as a live one. It is not any more."""
    listing = AsyncMock(return_value=[])
    with patch.object(interests, "_require_owner_or_admin", new=AsyncMock(return_value={})), \
         patch.object(interests.interests_repo, "list_matches_for_profile", new=listing):
        await interests.list_matches(profile_id="p-1", viewer={"role": "admin"})

    assert listing.await_args.kwargs["exclude_states"] == ["stale"]
    assert listing.await_args.kwargs["states"] is None


@pytest.mark.asyncio
async def test_asking_for_stale_explicitly_still_returns_it():
    """The row is kept rather than deleted so "why did that disappear" stays
    answerable; it has to remain fetchable for that to mean anything."""
    listing = AsyncMock(return_value=[])
    with patch.object(interests, "_require_owner_or_admin", new=AsyncMock(return_value={})), \
         patch.object(interests.interests_repo, "list_matches_for_profile", new=listing):
        await interests.list_matches(
            profile_id="p-1", viewer={"role": "admin"}, states=["stale"]
        )

    assert listing.await_args.kwargs["states"] == ["stale"]


# ── the worker wrappers swallow failures ─────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failing_revalidation_does_not_raise():
    """It is chained off indexing; raising here would fail the indexing that
    triggered it, and the sweep is the backstop anyway."""
    with patch.object(interests, "revalidate_profile",
                      new=AsyncMock(side_effect=RuntimeError("boom"))), \
         patch("app.core.marketplace_config.get_marketplace_config", return_value=None):
        result = await standing_interests.revalidate_profile_task({}, "p-1")

    assert result == {"cursors_reset": 0, "checked": 0, "retired": 0, "restored": 0}
