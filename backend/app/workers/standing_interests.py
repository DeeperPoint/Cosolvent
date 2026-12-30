"""Background tasks for deferred matching.

``match_on_arrival_task`` is chained off profile indexing rather than off the
service calls that change a profile. Indexing is what produces the embedding the
scorer needs, so enqueueing from the service would race it: the task would find no
vector, decline to score, and leave the work to the sweep. Chaining guarantees the
ordering instead of hoping for it.

``revalidate_profile_task`` is a separate task from the arrival one rather than a
second step inside it, even though both fire on the same edit. They fail
independently: a revalidation that throws must not cost the edit its new matches,
and an arrival pass that throws must not leave a retracted match on display. One
task doing both would couple those two outcomes for no gain.

``standing_interest_sweep`` is the safety net described in
``discovery/interests.py``. It runs every fifteen minutes rather than hourly like
the deal reminders, because reminders are day-grained while a match a participant
is waiting for is not.

Both swallow their exceptions. A failed match pass must not fail the indexing that
triggered it, and the sweep's own redundancy means a lost tick costs latency rather
than correctness.
"""

from __future__ import annotations

import logging

from app.core.marketplace_config import get_marketplace_config

logger = logging.getLogger("cosolvent.worker.interests")


async def match_on_arrival_task(ctx: dict, profile_id: str) -> dict:
    from app.modules.discovery import interests

    try:
        result = await interests.match_arrival(get_marketplace_config(), profile_id)
        if result.get("matches"):
            logger.info("arrival %s matched: %s", profile_id, result)
        return result
    except Exception:
        logger.exception("arrival matching failed for %s", profile_id)
        return {"interests": 0, "matches": 0}


async def revalidate_profile_task(ctx: dict, profile_id: str) -> dict:
    """Re-check matches a material edit to ``profile_id`` could have invalidated."""
    from app.modules.discovery import interests

    try:
        result = await interests.revalidate_profile(get_marketplace_config(), profile_id)
        if result.get("retired") or result.get("restored"):
            logger.info("revalidated %s: %s", profile_id, result)
        return result
    except Exception:
        logger.exception("revalidation failed for %s", profile_id)
        return {"cursors_reset": 0, "checked": 0, "retired": 0, "restored": 0}


async def standing_interest_sweep(ctx: dict) -> dict:
    from app.modules.discovery import interests

    try:
        result = await interests.sweep(get_marketplace_config())
        logger.info("standing interest sweep: %s", result)
        return result
    except Exception:
        logger.exception("standing interest sweep failed")
        return {"expired": 0, "retired": 0, "interests": 0, "candidates": 0, "matches": 0}
