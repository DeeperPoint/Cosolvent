"""Gate coverage: who each hard gate blocks, and who each escape hatch unlocks.

The curator's view of Loop-2. A gap signal only says "gate X is blocking someone";
this says how many, which values of the gated field they hold, which routes already
unlock them (and for which counterparties), and what a draft route WOULD unlock --
so a curator can see the effect of a route before saving it.

Computed with the matching engine's own predicates (``_check_gate``,
``_condition_passes``, ``_is_citable_hatch``), across every active profile, so the
numbers are exactly what suggested_matches would produce pair by pair. A route can be
two-sided (it reads the searcher's fields too), so it is evaluated against every
active profile of the searching types; "unlocks N" means N candidates are unlocked
for at least one searcher, and "pairs" counts candidate-searcher pairs.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from app.core.marketplace_config import MarketplaceConfig
from app.modules.discovery.matching import _check_gate, _condition_passes, _is_citable_hatch
from app.modules.knowledge import active_escape_hatches
from app.modules.profiles import repository as profiles_repo

_MAX_PROFILES = 2000


def _value_key(v: Any) -> str:
    if v in (None, "", []):
        return "(empty)"
    return ", ".join(map(str, v)) if isinstance(v, list) else str(v)


def _route_reach(
    hatch: dict[str, Any], failing: list[dict[str, Any]], searchers: list[dict[str, Any]] | dict[str, list[dict[str, Any]]]
) -> tuple[set[str], int]:
    """Candidates (ids) this route's condition unlocks for at least one searcher, and
    the number of candidate-searcher pairs it unlocks. Ignores citability on purpose:
    the caller reports whether the route is allowed to act. ``searchers`` is either one list
    (the rule blocks the candidate for everyone) or, per candidate id, the searchers whose
    own rule blocks them (a rule each searcher sets for itself, ``value_field``)."""
    cond = hatch.get("condition", {}) or {}
    unlocked: set[str] = set()
    pairs = 0
    for c in failing:
        cf = c.get("fields", {}) or {}
        mine = searchers.get(str(c["_id"]), []) if isinstance(searchers, dict) else searchers
        n = sum(1 for s in mine if _condition_passes(cf, cond, s.get("fields", {}) or {}))
        if n:
            unlocked.add(str(c["_id"]))
            pairs += n
    return unlocked, pairs


async def gate_coverage(
    config: MarketplaceConfig, draft: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Coverage for every configured hard gate. ``draft`` ({gate_name, condition}) is a
    route not yet saved: its reach is reported under that gate's ``draft`` key."""
    hatches_by_gate = await active_escape_hatches()
    gates_out: list[dict[str, Any]] = []
    for pt in config.participant_types:
        profile = config.discovery.matching.profile_for(pt.slug)
        if profile is None or not profile.hard_gates:
            continue
        candidates = await profiles_repo.list_profiles(pt.slug, status="active", limit=_MAX_PROFILES)
        searchers: list[dict[str, Any]] = []
        for other in config.participant_types:
            if other.slug != pt.slug:
                searchers += await profiles_repo.list_profiles(other.slug, status="active", limit=_MAX_PROFILES)

        for gate in profile.hard_gates:
            # Who the rule blocks, pair by pair: a rule a searcher sets for itself (value_field)
            # blocks a candidate only for the searchers who set it.
            blocked_for: dict[str, list[dict[str, Any]]] = {}
            for c in candidates:
                val = (c.get("fields") or {}).get(gate.field)
                if gate.value_field:
                    who = [s for s in searchers if not _check_gate(val, gate, s.get("fields") or {})[0]]
                else:
                    who = searchers if not _check_gate(val, gate)[0] else []
                if who:
                    blocked_for[str(c["_id"])] = who
            failing = [c for c in candidates if str(c["_id"]) in blocked_for]
            routes = []
            unlocked_any: set[str] = set()
            for h in hatches_by_gate.get(gate.name, []):
                reach, pairs = _route_reach(h, failing, blocked_for)
                citable = _is_citable_hatch(h)
                if citable:
                    unlocked_any |= reach
                routes.append({
                    "id": h.get("id"),
                    "rationale": h.get("rationale", ""),
                    "condition": h.get("condition", {}),
                    "granting_authority": h.get("granting_authority"),
                    "edition": h.get("edition"),
                    "evidence_status": h.get("evidence_status"),
                    # A route acts only once cited and confirmed; until then its reach is
                    # what it WOULD unlock.
                    "active": citable,
                    "unlocks_candidates": len(reach),
                    "unlocks_pairs": pairs,
                })
            still = [c for c in failing if str(c["_id"]) not in unlocked_any]
            entry: dict[str, Any] = {
                "gate": gate.name,
                "target_type": pt.slug,
                "field": gate.field,
                "op": gate.op,
                "value": gate.value,
                "value_field": gate.value_field,
                "candidates": len(candidates),
                "blocked": len(failing),
                "blocked_by_value": dict(Counter(_value_key((c.get("fields") or {}).get(gate.field)) for c in failing)),
                "unlocked": len(unlocked_any),
                "still_blocked": len(still),
                "still_blocked_by_value": dict(Counter(_value_key((c.get("fields") or {}).get(gate.field)) for c in still)),
                "searchers": len(searchers),
                "routes": routes,
            }
            if draft and draft.get("gate_name") == gate.name:
                reach, pairs = _route_reach({"condition": draft.get("condition", {})}, failing, blocked_for)
                newly = reach - unlocked_any
                entry["draft"] = {
                    "unlocks_candidates": len(reach),
                    "newly_unlocked": len(newly),
                    "unlocks_pairs": pairs,
                    "newly_unlocked_by_value": dict(Counter(
                        _value_key((c.get("fields") or {}).get(gate.field)) for c in failing if str(c["_id"]) in newly
                    )),
                }
            gates_out.append(entry)
    return {"gates": gates_out}


_REACH_BANDS = [(0, 0, "none"), (1, 5, "1-5"), (6, 20, "6-20"), (21, 10**9, "21+")]


def _band(n: int) -> str:
    return next(label for lo, hi, label in _REACH_BANDS if lo <= n <= hi)


async def market_reach(config: MarketplaceConfig) -> dict[str, Any]:
    """How many counterparties would actually rank each profile -- the full engine
    score (slots, hard gates, escape hatches, blocker screen), not raw similarity.

    For every participant type with a matching profile, every active profile of the
    other types runs the real suggested_matches against it; a candidate's *reach* is the
    number of those searchers that rank it (gated candidates do not count). Reported as
    bands, broken down by the value of the type's first hard-gate field, so a thin
    market shows up as who is invisible and why. Costs one match run per searcher.
    """
    from app.modules.discovery.matching import MAX_LIMIT, suggested_matches

    out: list[dict[str, Any]] = []
    admin = {"_id": "analytics", "role": "admin"}
    for pt in config.participant_types:
        profile = config.discovery.matching.profile_for(pt.slug)
        if profile is None:
            continue
        targets = await profiles_repo.list_profiles(pt.slug, status="active", limit=_MAX_PROFILES)
        reach: Counter[str] = Counter({str(t["_id"]): 0 for t in targets})
        gated_by: Counter[str] = Counter()
        searchers = 0
        for other in config.participant_types:
            if other.slug == pt.slug:
                continue
            for s in await profiles_repo.list_profiles(other.slug, status="active", limit=_MAX_PROFILES):
                try:
                    res = await suggested_matches(
                        config, profile_id=str(s["_id"]), type_slug=other.slug, viewer=admin,
                        target_type=pt.slug, limit=MAX_LIMIT, min_score=0.0,
                    )
                except Exception:  # not indexed yet, etc. -- skip that searcher
                    continue
                searchers += 1
                for r in res["results"]:
                    reach[r["id"]] += 1
                for g in res.get("gated") or []:
                    gated_by[g["id"]] += 1

        gate_field = profile.hard_gates[0].field if profile.hard_gates else None
        by_value: dict[str, Counter[str]] = {}
        for t in targets:
            key = _value_key((t.get("fields") or {}).get(gate_field)) if gate_field else "all"
            by_value.setdefault(key, Counter())[_band(reach[str(t["_id"])])] += 1
        counts = list(reach.values())
        out.append({
            "target_type": pt.slug,
            "searchers": searchers,
            "targets": len(targets),
            "breakdown_field": gate_field,
            "bands": [b[2] for b in _REACH_BANDS],
            "overall": dict(Counter(_band(n) for n in counts)),
            "by_value": {k: dict(v) for k, v in by_value.items()},
            "median_reach": sorted(counts)[len(counts) // 2] if counts else 0,
            # Ranked by nobody at all, though at least one searcher scored them and a gate
            # stopped it: invisible because of a rule, not because of fit.
            "invisible_because_gated": sum(1 for k, n in reach.items() if n == 0 and gated_by[k] > 0),
        })
    return {"corridors": out}
