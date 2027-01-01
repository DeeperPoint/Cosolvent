"""Background task: index profiles to Postgres vectors."""

from __future__ import annotations

import logging

logger = logging.getLogger("cosolvent.worker.profileindex")


async def index_profile_task(ctx: dict, profile_id: str, rematch: bool = True) -> None:
    """Re-embed one profile, then fan out to deferred matching.

    ``rematch`` is the caller's materiality verdict. An edit that touched no field
    any scorer reads cannot move a pair, so there is nothing for the two matching
    tasks to find and they are skipped. The embedding is rebuilt either way --
    suppressing that would be an optimisation on the path that has to stay correct,
    and it costs one call.

    The flag only ever suppresses the *immediate* pass. The sweep selects
    candidates by ``profiles.updated_at``, which this edit bumped whatever it
    touched, so a verdict that turns out to be wrong costs one tick of latency and
    not a lost match. See ``discovery/materiality.py``.
    """
    from app.core.marketplace_config import get_marketplace_config
    from app.core.queue import enqueue_job
    from app.modules.profiles.repository import get_profile_by_id
    from app.modules.discovery.indexer import index_profile

    logger.info("Indexing profile %s", profile_id)
    profile = await get_profile_by_id(profile_id)
    if not profile:
        return

    config = get_marketplace_config()
    await index_profile(profile, config)

    if not rematch:
        logger.debug("profile %s: no material change, skipping the match pass", profile_id)
        return

    # Deferred matching hangs off indexing, not off the services that changed the
    # profile: the matcher needs the embedding this call just wrote, so enqueueing
    # any earlier would race it and leave every arrival to the sweep. Both are
    # best-effort -- the sweep is the backstop if an enqueue is lost -- and they are
    # two jobs rather than one so that neither can fail the other.
    await enqueue_job(
        "app.workers.standing_interests.match_on_arrival_task",
        profile_id,
        required=False,
    )
    await enqueue_job(
        "app.workers.standing_interests.revalidate_profile_task",
        profile_id,
        required=False,
    )
