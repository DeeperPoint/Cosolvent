"""Deals: names revealed in stages, the opening-story review, the synthetic stamp, the
route a deal depends on, readable briefs, and reopening after handoff.

Uses the neutral agriculture fixture (producers and buyers); every word a party sees
comes from marketplace.yaml (participant type names, the configured label field, stage
labels, the rule's label), never from one market's vocabulary.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from pydantic import ValidationError

from app.core.exceptions import ConflictError, ForbiddenError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.deals import composer
from app.modules.deals import service as deals
from app.modules.discovery import matching
from app.modules.profiles import labels

FIXTURES = Path(__file__).parent.parent / "test_config"
VERTICAL_WORDS = re.compile(r"jobseeker|employer|worker|hiring|trade", re.I)

PRODUCER = {"_id": "p-1", "user_id": "u-prod", "participant_type": "producer", "external_id": "SYN-PR-012",
            "is_synthetic": True, "fields": {"farm_name": "Hill Farm", "primary_crops": ["Barley", "Wheat"],
                                              "country": "USA"}}
BUYER = {"_id": "b-1", "user_id": "u-buy", "participant_type": "buyer",
         "fields": {"org_name": "Mill Co", "country": "Canada"}}
PROFILES = {"u-prod": PRODUCER, "u-buy": BUYER}


def _config(**story: Any) -> MarketplaceConfig:
    raw = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
    raw["story_progression"] = {
        "stage_labels": {"named": "identities revealed", "deal_context": "terms assembled"},
        "party_label_fields": {"producer": "primary_crops"},
        **story,
    }
    raw["discovery"]["matching"] = {"per_target": {"producer": {
        "vector_weight": 1.0,
        "hard_gates": [{"name": "canada_only", "field": "country", "op": "equals", "value": "Canada",
                        "label": "the buyer's rule that producers farm in Canada"}],
    }}}
    return MarketplaceConfig(**raw)


def _party(user_id: str, ptype: str) -> dict:
    return {"user_id": user_id, "participant_type": ptype, "role": "principal", "status": "active"}


def _deal(level: str = "anonymous", **extra: Any) -> dict:
    return {"_id": "d-1", "status": "active", "disclosure_level": level,
            "parties": [_party("u-prod", "producer"), _party("u-buy", "buyer")],
            "facilitator_slots": [], "created_at": datetime(2027, 3, 9, tzinfo=timezone.utc), **extra}


@pytest.fixture
def profiles():
    with patch("app.modules.profiles.repository.get_profile_by_user",
               new=AsyncMock(side_effect=lambda uid: PROFILES.get(uid))):
        yield


# ── config ───────────────────────────────────────────────────────


def test_stage_words_default_to_the_level_name():
    sp = _config().story_progression
    assert sp.stage_label("named") == "identities revealed"
    assert sp.stage_label("anonymous") == "anonymous"
    assert sp.agreed_text("named") == "Both sides agreed to move on to identities revealed."
    sp = _config(stage_agreed_text={"named": "Both sides chose to reveal who they are."}).story_progression
    assert sp.agreed_text("named") == "Both sides chose to reveal who they are."


@pytest.mark.parametrize("story,message", [
    ({"stage_labels": {"nope": "x"}}, "unknown disclosure level"),
    ({"stage_agreed_text": {"nope": "x"}}, "unknown disclosure level"),
    ({"opening_review_by": ["farmer"]}, "unknown participant type"),
    ({"party_label_fields": {"buyer": "primary_crops"}}, "is not a field of 'buyer'"),
    ({"party_label_fields": {"farmer": "x"}}, "unknown participant type"),
])
def test_bad_deal_options_fail_at_load(story, message):
    with pytest.raises(ValidationError, match=message):
        _config(**story)


# ── labels ───────────────────────────────────────────────────────


def test_short_ref_uses_the_record_number_else_the_profile_id():
    assert labels.short_ref(PRODUCER) == "PR-012"
    assert labels.short_ref({"_id": "3f9a21cc-0000", "participant_type": "buyer"}) == "BU-3F9A21"


def test_party_label_is_the_configured_field_or_the_type_name():
    cfg = _config()
    assert labels.party_label(cfg, PRODUCER) == "Barley PR-012"  # first item of a list
    assert labels.party_label(cfg, BUYER) == "Buyer BU-B-1"


async def test_names_appear_only_past_the_anonymous_stage(profiles):
    cfg = _config()
    anonymous = await deals._labelled(_deal("anonymous"), cfg)
    assert all("display_name" not in p for p in anonymous["parties"])
    assert [p["type_label"] for p in anonymous["parties"]] == ["producer", "buyer"]
    named = await deals._labelled(_deal("named"), cfg)
    assert [p["display_name"] for p in named["parties"]] == ["Barley PR-012", "Buyer BU-B-1"]


# ── composer ─────────────────────────────────────────────────────


def test_party_descriptor_by_stage():
    p = {"participant_type": "producer", "type_label": "grower"}
    assert composer._party_descriptor(p, "anonymous") == "a grower"
    assert composer._party_descriptor(p, "named") == "the grower"
    assert composer._party_descriptor({**p, "display_name": "Barley PR-012"}, "named") == "Barley PR-012 (grower)"


async def test_the_brief_reads_cleanly(profiles):
    cfg = _config()
    route = {"rationale": "Equivalent certification accepted", "rule": "the buyer's rule that producers farm in Canada",
             "would_have_blocked": True, "granting_authority": "Grain Act s.12", "edition": "2026",
             "requires": ["File the equivalence certificate"]}
    deal = await deals._labelled(_deal("deal_context", route=route, instrument="spot_contract",
                                       framework_scenario="no_framework"), cfg)
    version = {"disclosure_level": "deal_context", "narrative": "They agreed.", "snapshot": {
        "parties": {"label": "parties", "value": ["x"]},
        "instrument": {"label": "instrument", "value": "spot_contract"},
        "volume": {"label": "Volume", "value": 40, "unit": "t"},
        "crops": {"label": "Crops", "value": ["Barley", "Wheat"]},
    }}
    provenance = [{"seq": 1, "disclosure_level": "anonymous", "acknowledged_by": ["u-prod", "u-buy"]},
                  {"seq": 2, "disclosure_level": "named", "acknowledged_by": ["u-buy"]}]
    md = composer.render_brief_markdown(deal, version, "", provenance,
                                        stage_labels={"named": "identities revealed"})

    assert "**Generated:** 9 March 2027" in md
    assert "- Barley PR-012 (producer)" in md and "role:" not in md
    assert "## Route" in md and "Without it, the buyer's rule that producers farm in Canada would have stopped this pair." in md
    assert "Authority: Grain Act s.12 (2026)" in md and "- ☐ File the equivalence certificate" in md
    terms = md.split("## Agreed Terms")[1].split("## Instrument")[0]
    assert "**Volume:** 40 t" in terms and "**Crops:** Barley, Wheat" in terms
    assert "parties" not in terms and "instrument" not in terms
    assert "- spot contract" in md
    assert "- Version 1 (anonymous): acknowledged by both sides" in md
    assert "- Version 2 (identities revealed): acknowledged by Buyer BU-B-1 (buyer)" in md
    assert "Framework" not in md
    assert not VERTICAL_WORDS.search(md)


def test_no_route_section_without_a_route():
    md = composer.render_brief_markdown(_deal("deal_context"), {"disclosure_level": "deal_context"}, "", [])
    assert "## Route" not in md


# ── the route a deal depends on ──────────────────────────────────


async def test_pair_route_carries_a_flag_not_the_engines_reason():
    cfg = _config()
    hatch = {"id": "h1", "rationale": "Equivalent certification accepted", "condition":
             {"field": "primary_crops", "op": "in", "value": ["Barley"]}, "granting_authority": "Grain Act s.12",
             "evidence_status": "confirmed", "metadata": {"requires": ["File the equivalence certificate"]}}
    with patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={"canada_only": [hatch]})):
        route = await matching.pair_route(cfg, BUYER, PRODUCER)
    assert route["would_have_blocked"] is True
    assert route["rule"] == "the buyer's rule that producers farm in Canada"
    assert route["requires"] == ["File the equivalence certificate"]
    assert "USA" not in str(route) and "condition" not in route


# ── the opening review ───────────────────────────────────────────


class _Store:
    def __init__(self) -> None:
        self.deals: dict[str, dict] = {}

    async def create_deal(self, doc):
        doc = {**doc, "_id": "d-1"}
        self.deals["d-1"] = doc
        return doc

    async def get_deal(self, deal_id):
        return self.deals.get(deal_id)

    async def update_deal(self, deal_id, updates):
        self.deals[deal_id].update(updates)
        return self.deals[deal_id]


@pytest.fixture
def store(profiles):
    s = _Store()
    with patch.object(deals.repo, "create_deal", new=s.create_deal), \
         patch.object(deals.repo, "get_deal", new=s.get_deal), \
         patch.object(deals.repo, "update_deal", new=s.update_deal), \
         patch.object(deals, "_recompute_versions", new=AsyncMock(return_value=([], []))), \
         patch.object(deals, "_compose_and_publish", new=AsyncMock()) as compose, \
         patch.object(deals, "_notify", new=AsyncMock()) as notify, \
         patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
         patch("app.modules.auth.repository.find_user_by_id",
               new=AsyncMock(return_value={"_id": "u-prod", "participant_type": "producer"})):
        s.compose, s.notify = compose, notify
        yield s


async def _open(cfg, context: str) -> dict:
    PRODUCER["fields"]["country"] = "Canada"  # no rule in the way
    body = SimpleNamespace(conversation_id=None, counterparty_user_id="u-prod", counterparty_user_ids=None,
                           context=context)
    try:
        return await deals.create_deal({"_id": "u-buy", "participant_type": "buyer"}, body, cfg)
    finally:
        PRODUCER["fields"]["country"] = "USA"


async def test_without_review_the_story_is_composed_at_once(store):
    view = await _open(_config(), "Line one\nLine two")
    store.compose.assert_awaited_once()
    assert "opening_review" not in view


async def test_the_opening_story_waits_for_the_party_it_is_about(store):
    cfg = _config(opening_review_by=["producer"])
    view = await _open(cfg, "Grows barley\nSmall debt last year\n")
    store.compose.assert_not_called()
    assert store.notify.call_args.kwargs["ntype"] == "deal_opening_review"
    # The opener (buyer) sees neither the text nor the lines.
    assert view["context"] == "" and view["opening_review"] == {"status": "pending", "by": "u-prod"}
    # The producer sees the lines to review.
    mine = await deals._deal_view("d-1", {"_id": "u-prod"}, cfg)
    assert mine["opening_review"]["items"] == ["Grows barley", "Small debt last year"]

    with pytest.raises(ForbiddenError):
        await deals.approve_opening("d-1", {"_id": "u-buy"}, [], cfg)
    await deals.approve_opening("d-1", {"_id": "u-prod"}, [1, 99], cfg)
    assert store.deals["d-1"]["context"] == "Grows barley"
    assert store.compose.call_args.kwargs["text_inputs"] == ["Grows barley"]
    assert store.deals["d-1"]["opening_review"]["struck"] == 1
    with pytest.raises(ConflictError):
        await deals.approve_opening("d-1", {"_id": "u-prod"}, [], cfg)


async def test_a_party_of_the_reviewing_type_who_opens_the_deal_is_not_asked(store):
    cfg = _config(opening_review_by=["buyer"])
    await _open(cfg, "Needs 40 t")
    store.compose.assert_awaited_once()


# ── synthetic stamp, stage words, reopening ──────────────────────


async def test_every_brief_of_a_synthetic_deal_is_stamped(profiles):
    final = {"is_final": True, "brief": {"markdown": "# Deal Brief"}}
    with patch.object(deals.repo, "get_deal", new=AsyncMock(return_value=_deal("deal_context"))), \
         patch.object(deals.repo, "list_versions", new=AsyncMock(return_value=[final])):
        brief = await deals.get_brief("d-1", {"_id": "u-buy"}, _config())
    assert brief["markdown"].startswith(deals.SYNTHETIC_STAMP)
    assert brief["synthetic"] is True
    assert final["brief"]["markdown"] == "# Deal Brief"  # the stored record is untouched


async def test_view_shows_stage_words_and_names_after_the_reveal(store):
    cfg = _config()
    store.deals["d-1"] = _deal("named")
    view = await deals._deal_view("d-1", {"_id": "u-buy"}, cfg)
    assert view["stage_label"] == "identities revealed"
    assert view["party_labels"] == {"u-prod": "Barley PR-012", "u-buy": "Buyer BU-B-1"}
    assert view["synthetic"] is True
    store.deals["d-1"] = _deal("anonymous")
    assert "party_labels" not in await deals._deal_view("d-1", {"_id": "u-buy"}, cfg)


@pytest.mark.parametrize("status,allowed", [("handoff", True), ("brief_ready", True),
                                            ("closed", False), ("cancelled", False)])
async def test_reopen_after_handoff(store, status, allowed):
    store.deals["d-1"] = _deal("deal_context", status=status)
    milestone = {"_id": "v1", "state": deals.story.MILESTONE, "seq": 1}
    with patch.object(deals, "_recompute_versions", new=AsyncMock(return_value=([milestone], []))):
        if allowed:
            await deals.reopen("d-1", {"_id": "u-buy"}, "volume", _config())
            assert store.deals["d-1"]["status"] == "active"
            assert store.notify.call_args.kwargs["ntype"] == "deal_reopened"
        else:
            with pytest.raises(ConflictError):
                await deals.reopen("d-1", {"_id": "u-buy"}, "volume", _config())
