"""Searcher-owned hard gates, the `covers` op, two-sided escape-hatch conditions, and the
window_coverage / answer_agreement comparators.

Written against the neutral agriculture fixture (producers and buyers): nothing here is
specific to one market. A buyer sets its own requirements on its own profile, and only
producers meeting them pass; a buyer that sets none screens no one.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from pydantic import ValidationError

from app.core.marketplace_config import (
    HardGate,
    MarketplaceConfig,
    MatchingConfig,
    MatchProfile,
    MatchSlot,
    load_marketplace_config,
)
from app.modules.discovery import matching
from app.modules.knowledge.schemas import EscapeHatchCondition

FIXTURES = Path(__file__).parent.parent / "test_config"

REQUIRED_CROPS = HardGate(
    name="grows_required_crops", field="primary_crops", op="covers", value_field="required_crops"
)


def _hatch(condition: dict) -> dict:
    return {"id": "h1", "rationale": "equivalent supply", "condition": condition,
            "granting_authority": "Grain Act s.12", "evidence_status": "confirmed"}


# ── the `covers` op ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "have,need,ok",
    [
        (["Wheat", "Barley"], ["Wheat"], True),
        (["Wheat", "Barley"], ["Wheat", "Barley"], True),
        (["Wheat"], ["Wheat", "Barley"], False),
        ("Wheat", ["Wheat"], True),  # a scalar counts as a one-item list
        (["Wheat"], "Wheat", True),
        ([], ["Wheat"], False),
        (["Wheat"], [], True),  # nothing required
    ],
)
def test_covers(have, need, ok):
    passed, reason = matching._apply_op(have, "primary_crops", "covers", need)
    assert passed is ok
    if not ok:
        assert reason.startswith("primary_crops is missing")


def test_covers_names_what_is_missing():
    _, reason = matching._apply_op(["Wheat"], "primary_crops", "covers", ["Oats", "Barley", "Wheat"])
    assert reason == "primary_crops is missing Barley, Oats"


# ── searcher-owned rules (value_field) ───────────────────────────


def test_the_rule_is_read_from_the_searcher():
    buyer = {"required_crops": ["Barley"]}
    assert matching._check_gate(["Wheat", "Barley"], REQUIRED_CROPS, buyer)[0] is True
    passed, reason = matching._check_gate(["Wheat"], REQUIRED_CROPS, buyer)
    assert passed is False and "Barley" in reason


@pytest.mark.parametrize("unset", [{}, {"required_crops": None}, {"required_crops": ""},
                                   {"required_crops": []}])
def test_a_searcher_who_set_no_rule_screens_no_one(unset):
    assert matching.gate_applies(REQUIRED_CROPS, unset) is False
    assert matching._check_gate(None, REQUIRED_CROPS, unset) == (True, "")


def test_with_no_searcher_a_searcher_owned_rule_is_not_applied():
    assert matching._check_gate([], REQUIRED_CROPS, None) == (True, "")


def test_a_fixed_rule_ignores_the_searcher():
    gate = HardGate(name="ca_only", field="country", op="equals", value="Canada")
    assert matching.gate_applies(gate, None) is True
    assert matching._check_gate("USA", gate, {"country": "USA"})[0] is False


def test_evaluate_gates_reports_a_searcher_rule_like_any_other():
    res = matching._evaluate_gates({"primary_crops": ["Wheat"]}, [REQUIRED_CROPS], {},
                                   {"required_crops": ["Barley"]})
    assert res[0]["passed"] is False
    assert "Barley" in res[0]["reason"]


# ── config validation ────────────────────────────────────────────


def _raw_config(gate: dict) -> dict[str, Any]:
    raw = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
    for section in raw["profile_schemas"]["buyer"]["sections"]:
        section["fields"].append({"name": "required_crops", "label": "Crops we require",
                                  "type": "multi_select", "options": ["Wheat", "Barley"],
                                  "visibility": "private"})
    raw["discovery"]["matching"] = {"per_target": {"producer": {"vector_weight": 1.0, "hard_gates": [gate]}}}
    return raw


def test_a_searcher_owned_gate_loads_from_yaml():
    cfg = MarketplaceConfig(**_raw_config(
        {"name": "grows_required_crops", "field": "primary_crops", "op": "covers",
         "value_field": "required_crops"}))
    gate = cfg.discovery.matching.profile_for("producer").hard_gates[0]
    assert (gate.op, gate.value_field) == ("covers", "required_crops")


@pytest.mark.parametrize(
    "gate,message",
    [
        ({"name": "g", "field": "primary_crops", "op": "covers", "value_field": "no_such_field"},
         "unknown value_field"),
        ({"name": "g", "field": "primary_crops", "op": "covers", "value": ["Wheat"],
          "value_field": "required_crops"}, "either value or value_field"),
        ({"name": "g", "field": "primary_crops", "op": "present", "value_field": "required_crops"},
         "takes no value"),
        ({"name": "g", "field": "primary_crops", "op": "contains"}, "op"),
    ],
)
def test_bad_gates_fail_at_load(gate, message):
    with pytest.raises(ValidationError, match=message):
        MarketplaceConfig(**_raw_config(gate))


# ── two-sided escape-hatch conditions ────────────────────────────


def test_side_searcher_reads_the_searching_profile():
    cond = {"field": "accepts_equivalents", "op": "equals", "value": True, "side": "searcher"}
    assert matching._condition_passes({}, cond, {"accepts_equivalents": True})
    assert not matching._condition_passes({"accepts_equivalents": True}, cond, {})


def test_value_field_compares_with_the_searcher_value():
    cond = {"field": "country", "op": "equals", "value_field": "country"}
    assert matching._condition_passes({"country": "USA"}, cond, {"country": "USA"})
    assert not matching._condition_passes({"country": "Canada"}, cond, {"country": "USA"})
    # The searcher left it empty -> fails closed.
    assert not matching._condition_passes({"country": "USA"}, cond, {})


def test_all_needs_every_part_and_is_never_vacuous():
    cond = {"all": [
        {"field": "accepts_equivalents", "op": "equals", "value": True, "side": "searcher"},
        {"field": "primary_crops", "op": "covers", "value": ["Wheat"]},
    ]}
    buyer = {"accepts_equivalents": True}
    assert matching._condition_passes({"primary_crops": ["Wheat"]}, cond, buyer)
    assert not matching._condition_passes({"primary_crops": ["Barley"]}, cond, buyer)
    assert not matching._condition_passes({"primary_crops": ["Wheat"]}, cond, {})
    assert not matching._condition_passes({"primary_crops": ["Wheat"]}, {"all": []}, buyer)


def test_one_sided_conditions_behave_as_before():
    cond = {"field": "country", "op": "equals", "value": "USA"}
    assert matching._condition_passes({"country": "USA"}, cond)
    assert matching._condition_passes({"country": "USA"}, cond, {"country": "Canada"})


def test_a_two_sided_route_unlocks_a_searcher_owned_rule():
    """The buyer requires Barley; this buyer also accepts any producer growing a crop it
    lists as equivalent. The route reads both sides."""
    route = _hatch({"all": [
        {"field": "accepts_equivalents", "op": "equals", "value": True, "side": "searcher"},
        {"field": "primary_crops", "op": "in", "value": ["Wheat"]},
    ]})
    buyer = {"required_crops": ["Barley"], "accepts_equivalents": True}
    res = matching._evaluate_gates({"primary_crops": ["Wheat"]}, [REQUIRED_CROPS],
                                   {"grows_required_crops": [route]}, buyer)
    assert res[0]["passed"] is True and res[0]["unlocked"] is True
    assert "Barley" in res[0]["blocked_reason"]

    strict_buyer = {"required_crops": ["Barley"], "accepts_equivalents": False}
    res = matching._evaluate_gates({"primary_crops": ["Wheat"]}, [REQUIRED_CROPS],
                                   {"grows_required_crops": [route]}, strict_buyer)
    assert res[0]["passed"] is False


def test_the_admin_api_accepts_the_two_sided_condition_shapes():
    c = EscapeHatchCondition(**{"all": [
        {"field": "accepts_equivalents", "value": True, "side": "searcher"},
        {"field": "primary_crops", "op": "covers", "value_field": "required_crops"},
    ]})
    dumped = c.model_dump()
    assert matching._condition_passes(
        {"primary_crops": ["Wheat", "Barley"]}, dumped,
        {"accepts_equivalents": True, "required_crops": ["Barley"]},
    )
    with pytest.raises(ValidationError):
        EscapeHatchCondition()  # neither field nor all
    with pytest.raises(ValidationError):
        EscapeHatchCondition(field="x", side="both")


# ── comparators ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "a,b,coverage",
    [
        (["2027-01-01", "2027-12-31"], ["2027-03-01", "2027-03-31"], 1.0),  # one inside the other
        (["2027-03-01", "2027-03-31"], ["2027-01-01", "2027-12-31"], 1.0),  # symmetric
        (["2027-03-01", "2027-03-10"], ["2027-03-06", "2027-03-20"], 0.5),  # half the shorter
        (["2027-01-01", "2027-01-31"], ["2027-02-01", "2027-02-28"], 0.0),  # disjoint
        (["2027-03-01", "2027-03-01"], ["2027-03-01", "2027-03-01"], 1.0),  # single days
    ],
)
def test_window_coverage(a, b, coverage):
    assert matching._pair_score("window_coverage", a, b) == pytest.approx(coverage)


def test_window_coverage_never_marks_the_flexible_side_down():
    always = ["2027-01-01", "2027-12-31"]
    need = ["2027-06-01", "2027-06-30"]
    assert matching._pair_score("window_overlap", always, need) < 0.1
    assert matching._pair_score("window_coverage", always, need) == 1.0


def test_window_coverage_skips_a_missing_window():
    assert matching._pair_score("window_coverage", None, ["2027-01-01", "2027-01-02"]) is None


@pytest.mark.parametrize(
    "a,b,expected",
    [
        (["payment:net30", "delivery:farm_gate"], ["payment:net30", "delivery:depot"], (1, 2)),
        (["payment:net30"], ["delivery:depot"], (0, 0)),  # no question in common
        ("payment:net30", ["payment:net30"], (1, 1)),  # a single tag
        (["payment:net30", "junk"], ["payment:net60", "junk"], (0, 1)),  # untagged ignored
        (None, ["payment:net30"], (0, 0)),
    ],
)
def test_answer_agreement(a, b, expected):
    assert matching.answer_agreement(a, b) == expected


def test_answer_agreement_score():
    assert matching._pair_score("answer_agreement",
                                ["q1:a", "q2:b"], ["q1:a", "q2:c", "q3:x"]) == pytest.approx(0.5)
    # Nothing answered in common: the slot has no evidence, so it doesn't score.
    assert matching._pair_score("answer_agreement", ["q1:a"], ["q2:a"]) is None


# ── end to end through suggested_matches ─────────────────────────


def _buyer(required: list[str] | None) -> dict:
    fields: dict[str, Any] = {"org_name": "Mill Co", "country": "Canada"}
    if required is not None:
        fields["required_crops"] = required
    return {"_id": "b-1", "user_id": "u-1", "participant_type": "buyer", "status": "active",
            "fields": fields}


def _producer(pid: str, crops: list[str]) -> dict:
    return {
        "id": pid, "score": 0.9, "metadata": {"participant_type": "producer"},
        "profile": {"_id": pid, "user_id": f"u-{pid}", "participant_type": "producer",
                    "status": "active",
                    "fields": {"farm_name": pid, "country": "Canada", "primary_crops": crops}},
    }


async def _run(buyer: dict) -> dict:
    cfg = load_marketplace_config(FIXTURES / "agriculture.yaml")
    cfg.discovery.matching = MatchingConfig(per_target={"producer": MatchProfile(
        vector_weight=0.5,
        slots=[MatchSlot(name="geo", fields=["country"], comparator="scalar_eq", weight=0.5)],
        hard_gates=[REQUIRED_CROPS],
    )})
    candidates = [_producer("wheat-only", ["Wheat"]), _producer("both", ["Wheat", "Barley"])]
    with patch.object(matching.profiles_repo, "get_profile_by_id", new=AsyncMock(return_value=buyer)), \
         patch.object(matching.vector_service, "get_profile_embedding", new=AsyncMock(return_value=[0.1] * 1536)), \
         patch.object(matching.vector_service, "find_similar_profiles", new=AsyncMock(return_value=candidates)), \
         patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
         patch.object(matching, "maybe_record_gate_gap", new=AsyncMock()):
        return await matching.suggested_matches(
            cfg, profile_id="b-1", type_slug="buyer", viewer={"_id": "u-1", "role": "user"},
            target_type="producer")


async def test_each_buyer_screens_by_its_own_requirements():
    out = await _run(_buyer(["Barley"]))
    assert [r["id"] for r in out["results"]] == ["both"]
    assert [g["id"] for g in out["gated"]] == ["wheat-only"]


async def test_a_buyer_with_no_requirements_sees_everyone():
    out = await _run(_buyer(None))
    assert {r["id"] for r in out["results"]} == {"wheat-only", "both"}
    assert out["gated"] == []
