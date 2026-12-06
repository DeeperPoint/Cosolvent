"""Deterministic "why this match" story for one scored pair.

Built only from what the scorer already computed (slot scores, modifiers, gates and
escape-hatch unlocks) plus field values both sides may see. No LLM call, so the story
can be precomputed into the showcase cache, never invents a fact, and cannot leak:

* a field's *values* are named only when that field is visible at the ``authenticated``
  tier on BOTH participant types (it appears in both filtered views);
* a slot over a private field is described by its score alone;
* a rule the searcher set for itself (``value_field``) is described with the searcher's
  own requirement, which the story's reader (the searcher) already knows.

Market-agnostic: every word comes from marketplace.yaml (field labels, slot names,
participant type names) or from the gate / route records, never from one market's
vocabulary.
"""

from __future__ import annotations

import re
from typing import Any

from app.core.marketplace_config import MarketplaceConfig
from app.engine.visibility_engine import filter_fields_for_discovery

_YES_NO = {"true": "yes", "false": "no"}


def _label(config: MarketplaceConfig, types: list[str], field: str) -> str:
    """A field's label from the first schema that defines it; ``[...]`` hints dropped."""
    for t in types:
        schema = config.profile_schemas.get(t)
        fd = schema.get_field(field) if schema else None
        if fd:
            return re.sub(r"\s*\[.*?\]", "", fd.label)
    return field.replace("_", " ")


def _type_name(config: MarketplaceConfig, slug: str) -> str:
    pt = config.get_type(slug)
    return (pt.name if pt else slug.replace("_", " ")).lower()


def _as_set(v: Any) -> set[str]:
    if v in (None, "", []):
        return set()
    return {str(x) for x in v} if isinstance(v, list) else {str(v)}


def _fmt(values: set[str]) -> str:
    return ", ".join(sorted(_YES_NO.get(v.lower(), v.replace("_", " ")) for v in values))


def _humanize(name: str) -> str:
    return name.replace("_", " ").capitalize()


def _slot_point(
    config: MarketplaceConfig,
    types: list[str],
    slot: Any,
    score: float,
    self_vis: dict[str, Any],
    cand_vis: dict[str, Any],
    reason: str | None = None,
) -> str:
    pct = round(score * 100)
    name = _humanize(slot.name)
    if slot.comparator == "answer_agreement":
        # Gives the share only, never either side's answers, so it doesn't depend on the
        # answer fields being visible.
        return f"{name}: {pct}% of the questions you both answered got the same answer."
    visible = [f for f in slot.fields if f in self_vis and f in cand_vis]
    if not visible:
        return f"{name}: {pct}%."
    if slot.comparator == "reachability":
        # The reason names the slot's fields and the configured way's label, never a value;
        # it is shown only when the slot's fields are visible to this viewer on both sides.
        if reason and len(visible) == len(slot.fields):
            return f"{name}: {reason} ({pct}%)."
        return f"{name}: {pct}%."
    if slot.comparator in ("window_coverage", "window_overlap"):
        label = _label(config, types, visible[0])
        if pct == 0:
            return f"{label}: the two windows don't overlap."
        if slot.comparator == "window_coverage":
            if pct == 100:
                return f"{label}: the shorter window falls wholly inside the other."
            return f"{label}: {pct}% of the shorter window is covered."
        return f"{label}: the windows overlap by {pct}%."
    if slot.comparator == "numeric_proximity":
        f = visible[0]
        return (f"{_label(config, types, f)}: {_fmt(_as_set(self_vis.get(f)))} and "
                f"{_fmt(_as_set(cand_vis.get(f)))} ({pct}% close).")
    if slot.comparator == "scalar_eq":
        same = [f for f in visible
                if _as_set(self_vis.get(f)) and _as_set(self_vis[f]) == _as_set(cand_vis.get(f))]
        diff = [f for f in visible if f not in same]
        parts = [f"{name} {pct}%."]
        if same:
            parts.append("Same: " + "; ".join(
                f"{_label(config, types, f).lower()} ({_fmt(_as_set(self_vis[f]))})" for f in same) + ".")
        if diff:
            parts.append("Different: " + ", ".join(_label(config, types, f).lower() for f in diff) + ".")
        return " ".join(parts)
    # jaccard: set overlap of exact values
    f = visible[0]
    shared = _as_set(self_vis.get(f)) & _as_set(cand_vis.get(f))
    if shared:
        return f"{_label(config, types, f)} in common: {_fmt(shared)} ({pct}%)."
    return f"{_label(config, types, f)}: nothing in common ({pct}%)."


def _rule_sentence(
    config: MarketplaceConfig,
    types: list[str],
    profile: Any,
    g: dict[str, Any],
    cand_vis: dict[str, Any],
) -> str:
    """A failed hard rule in plain words, built from the rule's own definition."""
    gate = next((x for x in (profile.hard_gates if profile else []) if x.name == g.get("name")), None)
    if gate is None:
        return f"Rule not met: {g.get('reason') or g.get('name')}."
    cand_type = types[0]
    who = _type_name(config, cand_type)
    label = _label(config, types, gate.field).lower()
    if gate.value_field:
        # The searcher's own requirement: the reader is that searcher.
        whose = f"Your own requirement ({_label(config, types, gate.value_field).lower()})"
        if gate.op == "covers":
            missing = (g.get("reason") or "").split(" is missing ", 1)[-1].replace("_", " ")
            return f"{whose}: this {who}'s {label} is missing {missing}."
        return f"{whose}: this {who}'s {label} doesn't meet it."
    want = gate.value if isinstance(gate.value, list) else [gate.value]
    need = {
        "equals": f"must be {_fmt({str(v) for v in want})}",
        "in": f"must be one of {_fmt({str(v) for v in want})}",
        "gte": f"must be at least {gate.value}",
        "lte": f"must be at most {gate.value}",
        "present": "must be filled in",
        "covers": f"must include {_fmt({str(v) for v in want})}",
    }.get(gate.op, f"must meet {gate.op} {gate.value}")
    have = cand_vis.get(gate.field)
    has = (f"; this {who} has {_fmt(_as_set(have))}" if have not in (None, "", [])
           else f"; this {who} hasn't said")
    return f"Rule: {label} {need}{has}."


def _headline(score: float, gated: bool, unlocked: bool) -> str:
    pct = round(score * 100)
    if gated:
        return f"Blocked ({pct}% fit if it were allowed)"
    strength = "Strong" if score >= 0.7 else "Good" if score >= 0.55 else "Possible"
    suffix = ", unlocked by an approved route" if unlocked else ""
    return f"{strength} match ({pct}%){suffix}"


def build_match_story(
    config: MarketplaceConfig,
    self_type: str,
    self_fields: dict[str, Any],
    entry: dict[str, Any],
) -> dict[str, Any]:
    """Story for ``entry`` (one suggested_matches result or gated entry) as seen by the
    ``self_type`` profile whose raw fields are ``self_fields``."""
    cand_type = entry.get("participant_type", "")
    types = [cand_type, self_type]
    self_schema = config.profile_schemas.get(self_type)
    cand_schema = config.profile_schemas.get(cand_type)
    self_vis = (
        filter_fields_for_discovery(config, self_schema, self_fields, "authenticated")
        if self_schema else {}
    )
    cand_vis = entry.get("fields", {}) or {}
    if cand_schema:
        cand_vis = filter_fields_for_discovery(config, cand_schema, cand_vis, "authenticated")

    bd = entry.get("score_breakdown", {}) or {}
    profile = config.discovery.matching.profile_for(cand_type)
    points: list[str] = []

    slot_scores = bd.get("slots", {}) or {}
    slots = sorted(
        profile.slots, key=lambda s: -(slot_scores.get(s.name, {}).get("score", 0) * s.weight)
    ) if profile else []
    for slot in slots:
        if slot.name in slot_scores:
            points.append(
                _slot_point(config, types, slot, slot_scores[slot.name]["score"], self_vis, cand_vis,
                            slot_scores[slot.name].get("reason"))
            )
    if "vector" in bd:
        points.append(f"Overall profile similarity: {round(bd['vector'] * 100)}%.")

    for name, m in (bd.get("modifiers", {}) or {}).items():
        if not m.get("applied"):
            continue
        mod = next((x for x in profile.modifiers if x.name == name), None) if profile else None
        label = _label(config, types, mod.field) if mod else name.replace("_", " ")
        vals = _as_set(cand_vis.get(mod.field)) if mod else set()
        detail = f": {_fmt(vals)}" if vals else ""
        points.append(f"{label} on file{detail} (+{m.get('bonus')}).")

    route = None
    blocked: list[str] = []
    for g in bd.get("gates", []) or []:
        if g.get("unlocked"):
            ub = g.get("unlocked_by", {}) or {}
            route = {
                "gate": g.get("name"),
                "would_have_blocked": g.get("blocked_reason"),
                "rationale": ub.get("rationale", ""),
                "granting_authority": ub.get("granting_authority"),
                "edition": ub.get("edition"),
                "requires": ub.get("requires") or [],
            }
        elif not g.get("passed"):
            blocked.append(_rule_sentence(config, types, profile, g, cand_vis))

    return {
        "headline": _headline(float(entry.get("score", 0.0)), bool(entry.get("gated")), route is not None),
        "points": points,
        "route": route,
        "blocked": blocked,
    }
