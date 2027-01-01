"""One scorer, used by every path that scores a pair of profiles.

Scoring used to live inside ``suggested_matches``'s candidate loop, interleaved
with authorization, visibility filtering and response shaping. That was fine
while the live API was the only caller. It stopped being fine the moment a
background matcher needed to score the same pair: the second caller either
imports a private loop body it cannot reach, or it reimplements the arithmetic
and the two drift.

Drift here is not a cosmetic problem. A standing interest matched by the sweep
at 0.71 and re-scored by the API at 0.64 is a participant being shown a match
the system no longer believes in, or worse, a notification for a match that
never appears when they click through.

So the arithmetic lives here, once, as a pure function.

WHAT IS AND IS NOT IN THIS MODULE

In: the composite score, the weighted slots, the additive modifiers, the hard
gates and their escape hatches, the blocker screen, and the legacy
vector-plus-overlap blend for configs that declare no matching profile.

Out: anything that depends on *who is asking*. Visibility filtering, the
privacy ``hides_from`` check and the owner/admin authorization all stay with
the caller, because a score is a property of the pair and not of the viewer.
The background matcher has no viewer at all, which is precisely why the split
has to fall here.

Also out: I/O. Escape hatches are fetched by the caller and passed in, so one
request fetches them once and the sweep fetches them once per batch rather than
once per pair.

SCORER_VERSION

Every durable match row records the version that produced it, as a column rather
than inside the breakdown: it is provenance of the row, not an explanation of the
score, and the API breakdown stays byte-identical to what it returned before this
module existed. Without it, a scoring change leaves the table holding two
incompatible populations of scores with no way to tell them apart -- the same
failure the reference library already has with embedding models. Bump it whenever
a change here would move an existing pair's score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Bump when a change here would move an existing pair's score. Durable match
# rows carry this, so a later migration can find rows scored by an older rule.
SCORER_VERSION = "1"

# Legacy composite weights, used when a marketplace declares no matching profile
# for the target type. Sum to 1.0.
VECTOR_WEIGHT = 0.7
FIELD_OVERLAP_WEIGHT = 0.3


@dataclass(frozen=True)
class ScoredPair:
    """The scoring verdict on one ordered pair, independent of any viewer.

    ``blocked`` is kept separate from ``gate_failures`` on purpose. A blocker
    screen exclusion must be indistinguishable from a candidate the search never
    surfaced, on both sides -- see BlockerRule -- whereas a gate failure is
    returned to the owner with its reasons so the "why gated out" is visible.
    Collapsing the two would leak the former through the shape of the response.
    """

    score: float
    breakdown: dict[str, Any]
    blocked: bool = False
    gate_failures: list[str] = field(default_factory=list)
    unlocked_gates: list[dict[str, Any]] = field(default_factory=list)
    gate_results: list[dict[str, Any]] = field(default_factory=list)

    @property
    def gated(self) -> bool:
        """True when a hard gate excluded this pair from the ranked list."""
        return bool(self.gate_failures)

    @property
    def eligible(self) -> bool:
        """True when this pair belongs in a ranked list of real matches."""
        return not self.blocked and not self.gate_failures


def score_pair(
    config: Any,
    *,
    match_profile: Any,
    self_fields: dict[str, Any],
    cand_fields: dict[str, Any],
    vector_score: float,
    hatches_by_gate: dict[str, list[dict[str, Any]]] | None = None,
) -> ScoredPair:
    """Score one ordered pair: ``self_fields`` looking at ``cand_fields``.

    Pure: no database, no config mutation, no viewer. ``hatches_by_gate`` is the
    caller's already-fetched escape hatches, grouped by the gate they condition.

    The pair is ordered. Slot comparators and gates read the two sides
    differently, so scoring (A, B) is not scoring (B, A), and a caller matching
    an arriving profile against a stored interest must pass the interest owner
    as ``self_fields``.
    """
    # Imported here rather than at module scope: matching.py imports this module,
    # so a top-level import back into it would close a cycle at import time.
    from app.modules.discovery.matching import (
        _blocked_by_screen,
        _compute_field_overlap,
        _evaluate_gates,
        _slot_score,
        reach_score,
    )

    if match_profile is None:
        overlap = _compute_field_overlap(config.discovery.filter_fields, self_fields, cand_fields)
        composite = VECTOR_WEIGHT * vector_score + FIELD_OVERLAP_WEIGHT * overlap
        return ScoredPair(
            score=round(composite, 6),
            breakdown={
                "vector": round(vector_score, 6),
                "field_overlap": round(overlap, 6),
                "vector_weight": VECTOR_WEIGHT,
                "field_overlap_weight": FIELD_OVERLAP_WEIGHT,
            },
        )

    # The blocker screen runs before any arithmetic: a pair it excludes is not
    # scored at all, so no score for it can leak out through a breakdown.
    if _blocked_by_screen(self_fields, cand_fields, match_profile.blocker_screen):
        return ScoredPair(score=0.0, breakdown={}, blocked=True)

    composite = match_profile.vector_weight * vector_score
    slot_detail: dict[str, Any] = {}
    for slot in match_profile.slots:
        if slot.comparator == "reachability":
            s, how = reach_score(slot, self_fields, cand_fields)
            slot_detail[slot.name] = {"score": round(s, 6), "weight": slot.weight, "reason": how}
        else:
            s = _slot_score(slot.comparator, self_fields, cand_fields, slot.fields)
            slot_detail[slot.name] = {"score": round(s, 6), "weight": slot.weight}
        composite += slot.weight * s

    # Modifiers add on top of the weighted budget and never subtract, so a
    # candidate with no evidence scores exactly as if the modifier did not exist,
    # never worse. Clamp afterwards because the composite can now exceed 1.0.
    modifier_detail: dict[str, Any] = {}
    for modifier in match_profile.modifiers:
        applied = cand_fields.get(modifier.field) not in (None, "", [], False)
        bonus = modifier.max_bonus if applied else 0.0
        composite += bonus
        modifier_detail[modifier.name] = {"applied": applied, "bonus": bonus}
    composite = min(composite, 1.0)

    gate_results = _evaluate_gates(
        cand_fields, match_profile.hard_gates, hatches_by_gate or {}, self_fields
    )

    unlocked = [
        {
            "name": g["name"],
            "rationale": g["unlocked_by"].get("rationale", ""),
            # The citation travels with the unlock, not just the internal
            # decision: a route nobody can see is a route nobody can check.
            "granting_authority": g["unlocked_by"].get("granting_authority"),
            "edition": g["unlocked_by"].get("edition"),
        }
        for g in gate_results
        if g.get("unlocked")
    ]

    return ScoredPair(
        score=round(composite, 6),
        breakdown={
            "vector": round(vector_score, 6),
            "vector_weight": match_profile.vector_weight,
            "slots": slot_detail,
            "modifiers": modifier_detail,
            "gates": gate_results,
        },
        gate_failures=[g["name"] for g in gate_results if not g["passed"]],
        unlocked_gates=unlocked,
        gate_results=gate_results,
    )
