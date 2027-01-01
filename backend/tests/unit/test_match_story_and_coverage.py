"""Match story, gate coverage, the match report and blocked-pair deals.

Uses the neutral agriculture fixture (producers and buyers) with two rules on the
producer side: a fixed one (country must be Canada) and one each buyer sets for itself
(required_crops). Nothing here is specific to one market, and the stories must not use
any one market's words.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exceptions import ForbiddenError, register_exception_handlers
from app.core.marketplace_config import MarketplaceConfig
from app.modules.discovery import coverage, matching
from app.modules.discovery.match_story import build_match_story
from app.modules.discovery.schemas import MatchReportResponse, SuggestedMatchesResponse

FIXTURES = Path(__file__).parent.parent / "test_config"
VERTICAL_WORDS = re.compile(r"jobseeker|employer|worker|hiring|safety ticket|workplace", re.I)


def _config(slots: list[dict] | None = None, modifiers: list[dict] | None = None) -> MarketplaceConfig:
    raw = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
    buyer_fields = raw["profile_schemas"]["buyer"]["sections"][0]["fields"]
    buyer_fields += [
        {"name": "country", "label": "Country", "type": "select", "options": ["Canada", "USA"],
         "visibility": "public"},
        {"name": "required_crops", "label": "Crops we require [list]", "type": "multi_select",
         "options": ["Wheat", "Barley"], "visibility": "private"},
        {"name": "annual_production", "label": "Annual Production", "type": "number",
         "visibility": "protected"},
        {"name": "accepts_equivalents", "label": "Accepts equivalents", "type": "select",
         "options": ["true", "false"], "visibility": "private"},
    ]
    slots = slots or [{"name": "geography", "fields": ["country"], "comparator": "scalar_eq", "weight": 0.4}]
    raw["discovery"]["matching"] = {"per_target": {"producer": {
        "vector_weight": round(1.0 - sum(s["weight"] for s in slots), 6),
        "slots": slots,
        "modifiers": modifiers or [],
        "hard_gates": [
            {"name": "canada_only", "field": "country", "op": "equals", "value": "Canada"},
            {"name": "grows_required_crops", "field": "primary_crops", "op": "covers",
             "value_field": "required_crops"},
        ],
    }}}
    return MarketplaceConfig(**raw)


def _buyer(**fields: Any) -> dict:
    return {"_id": "b-1", "user_id": "ub-1", "participant_type": "buyer", "status": "active",
            "fields": {"org_name": "Mill Co", "country": "Canada", **fields}}


def _producer(pid: str, **fields: Any) -> dict:
    return {"_id": pid, "user_id": f"u-{pid}", "participant_type": "producer", "status": "active",
            "fields": {"farm_name": pid, "country": "Canada", "primary_crops": ["Wheat"], **fields}}


def _hatch(gate: str, condition: dict, **extra: Any) -> dict:
    return {"id": "h1", "gate_name": gate, "rationale": "equivalent supply", "condition": condition,
            "granting_authority": "Grain Act s.12", "edition": "2026",
            "evidence_status": "confirmed", **extra}


async def _matches(cfg, buyer, producers, hatches=None) -> dict:
    candidates = [{"id": p["_id"], "score": 0.8, "metadata": {"participant_type": "producer"},
                   "profile": p} for p in producers]
    with patch.object(matching.profiles_repo, "get_profile_by_id", new=AsyncMock(return_value=buyer)), \
         patch.object(matching.vector_service, "get_profile_embedding", new=AsyncMock(return_value=[0.1] * 4)), \
         patch.object(matching.vector_service, "find_similar_profiles", new=AsyncMock(return_value=candidates)), \
         patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value=hatches or {})), \
         patch.object(matching, "maybe_record_gate_gap", new=AsyncMock()):
        return await matching.suggested_matches(
            cfg, profile_id=buyer["_id"], type_slug="buyer",
            viewer={"_id": buyer["user_id"], "role": "user"}, target_type="producer")


def _all_story_text(out: dict) -> str:
    stories = [e["story"] for e in out["results"] + out["gated"]]
    return " ".join(" ".join([s["headline"], *s["points"], *s["blocked"]]) for s in stories)


# ── the story ────────────────────────────────────────────────────


async def test_every_scored_pair_gets_a_story():
    out = await _matches(_config(), _buyer(), [_producer("p1"), _producer("p2", country="USA")])
    assert all("story" in e for e in out["results"] + out["gated"])
    story = out["results"][0]["story"]
    assert story["headline"].startswith(("Strong", "Good", "Possible"))
    assert "Geography 100%. Same: country (Canada)." in story["points"]
    assert any(p.startswith("Overall profile similarity") for p in story["points"])


async def test_a_blocked_pair_says_which_rule_in_plain_words():
    out = await _matches(_config(), _buyer(), [_producer("p2", country="USA")])
    story = out["gated"][0]["story"]
    assert story["headline"].startswith("Blocked")
    assert story["blocked"] == ["Rule: country must be Canada; this producer has USA."]


async def test_a_searchers_own_rule_names_what_is_missing():
    out = await _matches(_config(), _buyer(required_crops=["Barley", "Wheat"]), [_producer("p1")])
    blocked = out["gated"][0]["story"]["blocked"]
    assert blocked == ["Your own requirement (crops we require): this producer's crops is missing Barley."]


async def test_a_route_is_shown_with_its_citation():
    hatches = {"canada_only": [_hatch("canada_only", {"field": "primary_crops", "op": "in", "value": ["Wheat"]})]}
    out = await _matches(_config(), _buyer(), [_producer("p2", country="USA")], hatches)
    story = out["results"][0]["story"]
    assert story["headline"].endswith("unlocked by an approved route")
    assert story["route"]["granting_authority"] == "Grain Act s.12"
    assert "country" in story["route"]["would_have_blocked"]


async def test_private_fields_are_scored_but_never_named():
    cfg = _config(slots=[{"name": "finances", "fields": ["financial_notes"], "comparator": "scalar_eq",
                          "weight": 0.3}])
    out = await _matches(cfg, _buyer(), [_producer("p1", financial_notes="secret debt")])
    text = " ".join(out["results"][0]["story"]["points"])
    assert "Finances:" in text
    assert "secret" not in text


def _story(cfg, slot_scores: dict, self_fields: dict, cand_fields: dict, **entry: Any) -> dict:
    bd = {"slots": {k: {"score": v, "weight": 0.25} for k, v in slot_scores.items()}}
    return build_match_story(cfg, "buyer", self_fields,
                             {"participant_type": "producer", "fields": cand_fields,
                              "score": 0.6, "score_breakdown": bd, **entry})


def test_window_and_answer_wording():
    cfg = _config(slots=[
        {"name": "timing", "fields": ["country"], "comparator": "window_coverage", "weight": 0.25},
        {"name": "terms", "fields": ["financial_notes"], "comparator": "answer_agreement", "weight": 0.25},
    ])
    story = _story(cfg, {"timing": 1.0, "terms": 0.5}, {"country": "Canada"}, {"country": "Canada"})
    assert "Country: the shorter window falls wholly inside the other." in story["points"]
    assert "Terms: 50% of the questions you both answered got the same answer." in story["points"]
    story = _story(cfg, {"timing": 0.0}, {"country": "Canada"}, {"country": "Canada"})
    assert "Country: the two windows don't overlap." in story["points"]


def test_modifier_and_proximity_wording():
    cfg = _config(
        slots=[{"name": "scale", "fields": ["annual_production"], "comparator": "numeric_proximity",
                "weight": 0.25}],
        modifiers=[{"name": "has_crops", "field": "primary_crops", "max_bonus": 0.05}],
    )
    story = _story(cfg, {"scale": 0.8}, {"annual_production": 100}, {"annual_production": 120,
                                                                     "primary_crops": ["Wheat"]},
                   score_breakdown={"slots": {"scale": {"score": 0.8, "weight": 0.25}},
                                    "modifiers": {"has_crops": {"applied": True, "bonus": 0.05}}})
    # annual_production is protected: hidden from the other side until both opt in, so the
    # story gives the score without either value.
    assert "Scale: 80%." in story["points"]
    assert not any("100" in p or "120" in p for p in story["points"])
    assert "Crops on file: Wheat (+0.05)." in story["points"]


async def test_stories_use_no_single_markets_words():
    hatches = {"canada_only": [_hatch("canada_only", {"field": "primary_crops", "op": "in", "value": ["Wheat"]})]}
    out = await _matches(_config(), _buyer(required_crops=["Barley"]),
                         [_producer("p1"), _producer("p2", country="USA"), _producer("p3", primary_crops=["Wheat", "Barley"])],
                         hatches)
    assert not VERTICAL_WORDS.search(_all_story_text(out))


async def test_the_response_model_keeps_story_and_modifiers():
    cfg = _config(modifiers=[{"name": "has_crops", "field": "primary_crops", "max_bonus": 0.05}])
    out = await _matches(cfg, _buyer(), [_producer("p1")])
    dumped = SuggestedMatchesResponse(**out).model_dump()
    assert dumped["results"][0]["story"]["headline"]
    assert dumped["results"][0]["score_breakdown"]["modifiers"]["has_crops"]["applied"] is True


# ── both sides of a pair ─────────────────────────────────────────


async def test_a_rule_on_one_side_blocks_the_pair_from_both_sides():
    cfg = _config()
    with patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})):
        usa = _producer("p2", country="USA")
        assert await matching.pair_block_reason(cfg, _buyer(), usa)
        assert await matching.pair_block_reason(cfg, usa, _buyer())  # the producer asks
        assert await matching.pair_block_reason(cfg, _buyer(), _producer("p1")) is None


async def test_an_approved_route_unblocks_the_pair():
    cfg = _config()
    hatches = {"canada_only": [_hatch("canada_only", {"field": "primary_crops", "op": "in", "value": ["Wheat"]})]}
    with patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value=hatches)):
        assert await matching.pair_block_reason(cfg, _producer("p2", country="USA"), _buyer()) is None


async def test_a_blocked_pair_cannot_start_a_deal_and_the_reason_is_not_revealed():
    from app.modules.deals import service as deals

    cfg = _config()
    usa = _producer("p2", country="USA")
    caller = {"_id": usa["user_id"], "participant_type": "producer"}
    body = SimpleNamespace(conversation_id=None, counterparty_user_id="ub-1", counterparty_user_ids=None)
    profiles = {usa["user_id"]: usa, "ub-1": _buyer()}
    with patch("app.modules.auth.repository.find_user_by_id",
               new=AsyncMock(return_value={"_id": "ub-1", "participant_type": "buyer"})), \
         patch("app.modules.profiles.repository.get_profile_by_user",
               new=AsyncMock(side_effect=lambda uid: profiles.get(uid))), \
         patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
         patch.object(deals.repo, "insert_deal", new=AsyncMock(), create=True) as insert:
        with pytest.raises(ForbiddenError) as exc:
            await deals.create_deal(caller, body, cfg)
    assert exc.value.message == deals.PAIR_BLOCKED
    assert "Canada" not in exc.value.message
    insert.assert_not_called()


async def test_demo_open_skips_counterparties_the_caller_cannot_deal_with(monkeypatch):
    from app.modules.deals import service as deals

    cfg = _config()
    cfg.participant_types[0].role = "supply"  # producer
    cfg.participant_types[1].role = "demand"  # buyer
    buyer = {**_buyer(), "is_synthetic": True}
    blocked_buyer = {**_buyer(required_crops=["Barley"]), "_id": "b-2", "user_id": "ub-2", "is_synthetic": True}
    chosen = {}

    async def fake_create(user, body, config):
        chosen["user"] = body.counterparty_user_id
        return {"id": "d1"}

    me = _producer("p1")
    with patch("app.modules.profiles.repository.list_profiles",
               new=AsyncMock(side_effect=lambda t, status=None, limit=None: [buyer, blocked_buyer] if t == "buyer" else [])), \
         patch("app.modules.profiles.repository.get_profile_by_user", new=AsyncMock(return_value=me)), \
         patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
         patch.object(deals, "create_deal", new=fake_create):
        for _ in range(10):
            await deals.demo_open({"_id": me["user_id"], "participant_type": "producer"}, cfg)
            assert chosen["user"] == "ub-1"


# ── the match report ─────────────────────────────────────────────


async def test_the_inverse_never_shows_the_other_sides_own_requirements():
    """The producer asks for its report on a buyer whose private rule it fails."""
    cfg = _config()
    me = _producer("p1")
    buyer = _buyer(required_crops=["Barley", "Wheat"])
    forward = {"id": "b-1", "participant_type": "buyer", "score": 0.7, "fields": {},
               "score_breakdown": {"vector": 0.7, "vector_weight": 1.0}}
    inverse_out = await _matches(cfg, buyer, [me])
    calls = iter([{"results": [forward], "gated": []}, inverse_out])

    with patch.object(matching, "suggested_matches", new=AsyncMock(side_effect=lambda *a, **k: next(calls))), \
         patch.object(matching.profiles_repo, "get_profile_by_id", new=AsyncMock(return_value=buyer)):
        report = await matching.match_report(cfg, profile_id="p1", type_slug="producer",
                                             viewer={"_id": me["user_id"]}, candidate_id="b-1")

    inverse = report["inverse"]
    assert inverse["gated"] is True
    text = str(inverse)
    assert "Barley" not in text  # the buyer's private requirement
    own = next(g for g in inverse["score_breakdown"]["gates"] if g["name"] == "grows_required_crops")
    assert own["reason"] == "doesn't meet this buyer's own requirement"
    assert "This buyer's own requirement isn't met." in inverse["story"]["blocked"]
    MatchReportResponse(**report)


# ── coverage ─────────────────────────────────────────────────────


async def test_gate_coverage_counts_who_each_rule_blocks_and_what_routes_unlock():
    cfg = _config()
    producers = [_producer("p1"), _producer("p2", country="USA"), _producer("p3", country="USA",
                                                                          primary_crops=["Barley"])]
    buyers = [_buyer(required_crops=["Barley"]), {**_buyer(), "_id": "b-2"}]
    hatches = {"canada_only": [_hatch("canada_only", {"field": "primary_crops", "op": "in", "value": ["Wheat"]})]}

    async def listing(t, status=None, limit=None):
        return producers if t == "producer" else buyers

    with patch.object(coverage.profiles_repo, "list_profiles", new=listing), \
         patch.object(coverage, "active_escape_hatches", new=AsyncMock(return_value=hatches)):
        out = await coverage.gate_coverage(cfg, draft={"gate_name": "canada_only", "condition":
                                                       {"field": "primary_crops", "op": "in", "value": ["Barley"]}})

    by_gate = {g["gate"]: g for g in out["gates"]}
    canada = by_gate["canada_only"]
    assert (canada["blocked"], canada["unlocked"], canada["still_blocked"]) == (2, 1, 1)
    assert canada["blocked_by_value"] == {"USA": 2}
    assert canada["routes"][0]["active"] is True and canada["routes"][0]["unlocks_candidates"] == 1
    assert canada["draft"] == {"unlocks_candidates": 1, "newly_unlocked": 1, "unlocks_pairs": 2,
                               "newly_unlocked_by_value": {"USA": 1}}
    own = by_gate["grows_required_crops"]
    # Only the buyer that set the rule blocks anyone: p1 and p2 lack Barley.
    assert own["blocked"] == 2 and own["value_field"] == "required_crops"


@pytest.fixture
def admin_client() -> TestClient:
    from app.core.dependencies import get_config, require_admin
    from app.modules.admin.router import router

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api/admin")
    app.dependency_overrides[require_admin] = lambda: {"_id": "a1", "role": "admin"}
    app.dependency_overrides[get_config] = _config
    return TestClient(app)


def test_route_evidence_on_an_unknown_route_is_404(admin_client):
    with patch("app.modules.knowledge.set_escape_hatch_evidence", new=AsyncMock(return_value=False)):
        r = admin_client.post("/api/admin/escape-hatches/not-a-uuid/evidence",
                              json={"evidence_status": "confirmed"})
    assert r.status_code == 404


async def test_evidence_setter_refuses_a_malformed_id():
    from app.modules.knowledge import set_escape_hatch_evidence

    assert await set_escape_hatch_evidence("not-a-uuid", "confirmed") is False


def test_preview_passes_the_draft_through(admin_client):
    with patch("app.modules.discovery.coverage.gate_coverage", new=AsyncMock(return_value={"gates": []})) as cov:
        r = admin_client.post("/api/admin/escape-hatches/preview", json={
            "gate_name": "canada_only",
            "condition": {"all": [{"field": "accepts_equivalents", "value": "true", "side": "searcher"},
                                  {"field": "primary_crops", "op": "in", "value": ["Wheat"]}]}})
    assert r.status_code == 200
    draft = cov.call_args.kwargs["draft"]
    assert draft["gate_name"] == "canada_only" and len(draft["condition"]["all"]) == 2
