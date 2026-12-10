"""The guided demo walk (``showcase.guided_walk`` in marketplace.yaml), for any marketplace.

  - ``anchor_pair``: one fixed (searcher, target) pair to walk an audience through, chosen the
    same way every time so every showing tells the same story: among synthetic profiles, the
    highest-scoring pair that a confirmed route lets through a rule. The rule is the walk's
    ``gate``, or by default any rule set for every searcher (not a searcher's own requirement).
  - ``scripted_slip``: "time passes". The target's date-range field moves by ``slip.days``
    (a delay, a late certificate) and the pair is re-scored, before and after side by side;
    ``undo`` puts the original dates back. Demo deployments only; it changes one synthetic
    profile and remembers the original on its record.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.core.marketplace_config import GuidedWalkConfig, MarketplaceConfig

CACHE_SECONDS = 600
_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
SLIP_KEY = "guided_slip"


def _walk(config: MarketplaceConfig) -> GuidedWalkConfig:
    walk = config.showcase.guided_walk
    if walk is None:
        raise NotFoundError("This market has no guided walk")
    return walk


def _viewer(profile: dict, participant_type: str) -> dict[str, Any]:
    return {"_id": profile["user_id"], "role": "user", "participant_type": participant_type}


def _qualifying_gates(config: MarketplaceConfig, walk: GuidedWalkConfig) -> set[str]:
    mp = config.discovery.matching.profile_for(walk.target_type)
    gates = mp.hard_gates if mp else []
    if walk.gate:
        return {g.name for g in gates if g.name == walk.gate}
    return {g.name for g in gates if not g.value_field}


async def anchor_pair(config: MarketplaceConfig, *, fresh: bool = False) -> dict[str, Any] | None:
    """The walk's fixed pair, or None when no route lets a pair through. Cached for ten
    minutes; a route change shows up after that (or with ``fresh``)."""
    from app.modules.discovery.matching import suggested_matches
    from app.modules.profiles import repository as profiles_repo
    from app.modules.profiles.labels import party_label

    walk = _walk(config)
    key = config.marketplace.name
    hit = _cache.get(key)
    if hit and not fresh and hit[0] > time.time() - CACHE_SECONDS:
        return hit[1]

    gates = _qualifying_gates(config, walk)
    searchers = sorted(
        [p for p in await profiles_repo.list_profiles(walk.searcher_type, status="active", limit=500)
         if p.get("is_synthetic")],
        key=lambda p: str(p.get("_id")),
    )
    best: tuple[float, dict, dict, dict] | None = None
    for searcher in searchers:
        try:
            res = await suggested_matches(
                config, profile_id=str(searcher["_id"]), type_slug=walk.searcher_type,
                target_type=walk.target_type, viewer=_viewer(searcher, walk.searcher_type),
                limit=100, min_score=0.0,
            )
        except Exception:
            continue
        for m in res.get("results", []):
            breakdown = m.get("score_breakdown") or {}
            unlocked = next((g for g in breakdown.get("gates") or []
                             if g.get("unlocked") and g.get("name") in gates), None)
            if unlocked and (best is None or m["score"] > best[0]):
                best = (m["score"], searcher, m, unlocked)

    pair = None
    if best:
        score, searcher, m, gate = best
        target = await profiles_repo.get_profile_by_id(str(m["id"])) or {"participant_type": walk.target_type}
        pair = {
            "searcher": {"profile_id": str(searcher["_id"]), "participant_type": walk.searcher_type,
                         "label": party_label(config, searcher)},
            "target": {"profile_id": str(m["id"]), "participant_type": walk.target_type,
                       "label": party_label(config, target)},
            "score": round(float(score), 2),
            "gate": gate.get("name"),
            "route": (gate.get("unlocked_by") or {}).get("rationale", ""),
        }
    _cache[key] = (time.time(), pair)
    return pair


async def _entry(config: MarketplaceConfig, walk: GuidedWalkConfig, searcher: dict, target_id: str) -> dict | None:
    from app.modules.discovery.matching import suggested_matches

    res = await suggested_matches(
        config, profile_id=str(searcher["_id"]), type_slug=walk.searcher_type, target_type=walk.target_type,
        viewer=_viewer(searcher, walk.searcher_type), limit=100, min_score=0.0,
    )
    return next((m for m in res.get("results", []) + (res.get("gated") or []) if str(m["id"]) == target_id), None)


def _snapshot(walk: GuidedWalkConfig, entry: dict | None, window: Any) -> dict[str, Any]:
    if entry is None:
        return {"window": window, "listed": False}
    slots = (entry.get("score_breakdown") or {}).get("slots") or {}
    out = {"window": window, "listed": True, "score": round(float(entry["score"]), 2),
           "gated": bool(entry.get("gated"))}
    if walk.slip and walk.slip.slot:
        out["slot"] = walk.slip.slot
        out["slot_score"] = round(float((slots.get(walk.slip.slot) or {}).get("score", 0.0)), 2)
    return out


async def _slipped_profile() -> dict | None:
    """The one target profile currently slipped (it remembers its searcher), if any."""
    from sqlalchemy import text

    from app.core.database import session_scope
    from app.modules.profiles import repository as profiles_repo

    async with session_scope() as session:
        row = (await session.execute(text(
            f"SELECT id FROM profiles WHERE jsonb_typeof(data->'{SLIP_KEY}') = 'object' LIMIT 1"
        ))).first()
    return await profiles_repo.get_profile_by_id(str(row[0])) if row else None


async def scripted_slip(config: MarketplaceConfig, undo: bool = False) -> dict[str, Any]:
    from app.core.demo_policy import is_demo
    from app.modules.profiles import repository as profiles_repo

    walk = _walk(config)
    if walk.slip is None:
        raise NotFoundError("This guided walk has no slip step")
    if not is_demo():
        raise ForbiddenError("The scripted walk only runs in a demo deployment.")
    slip = walk.slip

    # The slipped pair is remembered on the target's record, so undo finds the same two
    # profiles even if the anchor pair is recomputed in between.
    target = await _slipped_profile()
    if target is not None:
        searcher = await profiles_repo.get_profile_by_id(str(target[SLIP_KEY]["searcher_id"]))
    else:
        pair = await anchor_pair(config)
        if not pair:
            raise AppError("No guided pair available", status_code=404)
        searcher = await profiles_repo.get_profile_by_id(pair["searcher"]["profile_id"])
        target = await profiles_repo.get_profile_by_id(pair["target"]["profile_id"])
    if not searcher or not target:
        raise AppError("No guided pair available", status_code=404)

    window = (target.get("fields") or {}).get(slip.field)
    original = (target.get(SLIP_KEY) or {}).get("original")
    before = _snapshot(walk, await _entry(config, walk, searcher, str(target["_id"])), window)
    record: dict[str, Any] | None
    if undo:
        if not original:
            return {"slipped": False, "days": slip.days, "before": before, "after": before}
        new_window, record = original, None
    else:
        if original:  # already slipped: report it as it stands
            return {"slipped": True, "days": slip.days, "before": {"window": original, "listed": None},
                    "after": before}
        if not isinstance(window, list) or len(window) != 2:
            raise AppError(f"The guided target has no '{slip.field}' window to move", status_code=409)
        start, end = (date.fromisoformat(str(x)[:10]) for x in window)
        new_window = [(start + timedelta(days=slip.days)).isoformat(), (end + timedelta(days=slip.days)).isoformat()]
        record = {"original": window, "days": slip.days, "at": datetime.now(timezone.utc).isoformat(),
                  "searcher_id": str(searcher["_id"])}
    fields = {**(target.get("fields") or {}), slip.field: new_window}
    await profiles_repo.update_profile(str(target["_id"]), {"fields": fields, SLIP_KEY: record})
    after = _snapshot(walk, await _entry(config, walk, searcher, str(target["_id"])), new_window)
    return {"slipped": not undo, "days": slip.days, "before": before, "after": after}
