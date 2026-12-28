"""Every path that shows one participant's fields to another goes through ``visible_fields``
(engine/visibility_engine.py), and keeps the owner's ruling of 2026-12-20: another person sees
public fields only until both opt in; then contact fields and what the owner chose to share;
never a private field.

Market: tests/test_config/agriculture.yaml. A buyer ("ub-1") looks at a producer ("u-p1") whose
profile holds two markers: a protected value (7777) and a private one (PRIV-MARK). Each path is
run before opt-in (no deal, then a deal at the first level) and after it (a deal at the final
level, with and without the producer sharing the protected field).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from app.core.exceptions import AppError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.communication import service as comm_service
from app.modules.deals import service as deals_service
from app.modules.discovery import matching
from app.modules.discovery import service as discovery
from app.modules.profiles import service as profiles_service

FIXTURES = Path(__file__).parent.parent / "test_config"
PROTECTED, PRIVATE = 7777, "PRIV-MARK"


def _config() -> MarketplaceConfig:
    raw = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
    raw["profile_schemas"]["producer"]["sections"][0]["fields"].append(
        {"name": "contact_email", "label": "Email", "type": "text", "visibility": "protected",
         "reveal": "contact"})
    raw["discovery"]["matching"] = {"per_target": {"producer": {
        "vector_weight": 1.0, "slots": [], "modifiers": [],
        # A rule on the protected field: its reason would quote the producer's value.
        "hard_gates": [{"name": "big_enough", "field": "annual_production", "op": "gte", "value": 9000}],
    }}}
    raw.setdefault("communication", {})["summary_fields"] = {"producer": ["farm_name", "annual_production"]}
    raw.setdefault("story_progression", {})["party_label_fields"] = {"producer": "annual_production"}
    return MarketplaceConfig(**raw)


CONFIG = _config()
FIRST = CONFIG.story_progression.disclosure_levels[0]
FINAL = CONFIG.story_progression.disclosure_levels[-1]
BUYER_USER = {"_id": "ub-1", "participant_type": "buyer", "role": "user", "has_onboarded": True}
BUYER = {"_id": "b-1", "user_id": "ub-1", "participant_type": "buyer", "status": "active",
         "fields": {"org_name": "Mill Co"}}


def producer(shared: bool = False) -> dict[str, Any]:
    p: dict[str, Any] = {
        "_id": "p-1", "user_id": "u-p1", "participant_type": "producer", "status": "active",
        "fields": {"farm_name": "North Ridge", "country": "Canada", "primary_crops": ["Wheat"],
                   "annual_production": PROTECTED, "financial_notes": PRIVATE,
                   "contact_email": "grow@north.example"},
    }
    if shared:
        p["sharing"] = {"on_opt_in": ["annual_production"]}
    return p


def deal(level: str) -> dict[str, Any]:
    return {"_id": "d1", "status": "active", "disclosure_level": level, "parties": [
        {"user_id": "ub-1", "participant_type": "buyer", "role": "principal", "status": "active"},
        {"user_id": "u-p1", "participant_type": "producer", "role": "principal", "status": "active"}]}


# (deals the two share, whether the producer shared the protected field, what may show)
CASES = [
    pytest.param([], False, "public", id="strangers"),
    pytest.param([deal(FIRST)], True, "public", id="deal-before-opt-in"),
    pytest.param([deal(FINAL)], False, "contact", id="opted-in-not-shared"),
    pytest.param([deal(FINAL)], True, "shared", id="opted-in-and-shared"),
]


def check(text: str, fields: dict[str, Any] | None, expect: str) -> None:
    """``text`` is the whole response; ``fields`` the producer's fields in it, if it has any."""
    assert PRIVATE not in text
    if expect == "shared":
        assert str(PROTECTED) in text
    else:
        assert str(PROTECTED) not in text
    if fields is not None:
        assert fields["farm_name"] == "North Ridge"
        assert ("contact_email" in fields) is (expect != "public")


def deals_patch(deals):
    return patch("app.modules.deals.repository.list_deals_for_user", new=AsyncMock(return_value=deals))


# ── search and browse ──────────────────────────────────────────────────────

@pytest.mark.parametrize("deals, shared, expect", CASES)
async def test_search(deals, shared, expect):
    with deals_patch(deals), \
            patch.object(discovery.repo, "search_profiles", new=AsyncMock(return_value=[producer(shared)])), \
            patch.object(discovery.repo, "count_profiles", new=AsyncMock(return_value=1)):
        res = await discovery.search(CONFIG, viewer=BUYER_USER)
    check(json.dumps(res), res["results"][0]["fields"], expect)
    assert "user_id" not in res["results"][0] and "sharing" not in res["results"][0]


@pytest.mark.parametrize("deals, shared, expect", CASES)
async def test_browse_a_type(deals, shared, expect):
    with deals_patch(deals), \
            patch.object(discovery.repo, "search_profiles", new=AsyncMock(return_value=[producer(shared)])), \
            patch.object(discovery.repo, "count_profiles", new=AsyncMock(return_value=1)):
        res = await discovery.list_type(CONFIG, "producer", viewer=BUYER_USER)
    check(json.dumps(res), res["results"][0]["fields"], expect)


async def test_browse_signed_out_sees_public_only():
    with patch.object(discovery.repo, "search_profiles", new=AsyncMock(return_value=[producer(True)])), \
            patch.object(discovery.repo, "count_profiles", new=AsyncMock(return_value=1)):
        res = await discovery.list_type(CONFIG, "producer", viewer=None)
    check(json.dumps(res), res["results"][0]["fields"], "public")


# ── suggested matches, their stories and gate reasons ──────────────────────

async def _matches(deals, shared):
    cand = {"id": "p-1", "score": 0.8, "metadata": {"participant_type": "producer"}, "profile": producer(shared)}
    with deals_patch(deals), \
            patch.object(matching.profiles_repo, "get_profile_by_id", new=AsyncMock(return_value=BUYER)), \
            patch.object(matching.vector_service, "get_profile_embedding", new=AsyncMock(return_value=[0.1] * 4)), \
            patch.object(matching.vector_service, "find_similar_profiles", new=AsyncMock(return_value=[cand])), \
            patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
            patch.object(matching, "maybe_record_gate_gap", new=AsyncMock()):
        return await matching.suggested_matches(CONFIG, profile_id="b-1", type_slug="buyer", viewer=BUYER_USER)


@pytest.mark.parametrize("deals, shared, expect", CASES)
async def test_suggested_matches_story_and_gate_reason(deals, shared, expect):
    out = await _matches(deals, shared)
    entry = (out["results"] + out.get("gated", []))[0]
    assert entry.get("gated")   # 7777 < 9000: the rule fails, and its reason is returned
    check(json.dumps(out), entry["fields"], expect)
    if expect != "shared":
        gate = next(g for g in entry["score_breakdown"]["gates"] if g["name"] == "big_enough")
        assert gate["reason"] == "Annual Production doesn't meet this requirement"


async def test_an_admin_looking_at_matches_sees_the_whole_record():
    cand = {"id": "p-1", "score": 0.8, "metadata": {"participant_type": "producer"}, "profile": producer()}
    with patch.object(matching.profiles_repo, "get_profile_by_id", new=AsyncMock(return_value=BUYER)), \
            patch.object(matching.vector_service, "get_profile_embedding", new=AsyncMock(return_value=[0.1] * 4)), \
            patch.object(matching.vector_service, "find_similar_profiles", new=AsyncMock(return_value=[cand])), \
            patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
            patch.object(matching, "maybe_record_gate_gap", new=AsyncMock()):
        out = await matching.suggested_matches(CONFIG, profile_id="b-1", type_slug="buyer",
                                               viewer={"_id": "adm", "role": "admin"})
    assert out["gated"][0]["fields"]["financial_notes"] == PRIVATE


# ── conversation summaries ─────────────────────────────────────────────────

@pytest.mark.parametrize("deals, shared, expect", CASES)
async def test_conversation_summaries(deals, shared, expect):
    profiles = {"u-p1": producer(shared), "ub-1": BUYER}
    conv = {"id": "c1", "participants": [{"user_id": "ub-1", "participant_type": "buyer"},
                                         {"user_id": "u-p1", "participant_type": "producer"}]}
    with deals_patch(deals), patch("app.modules.profiles.repository.get_profile_by_user",
                                   new=AsyncMock(side_effect=lambda uid: profiles.get(uid))):
        out = await comm_service._with_people(conv, CONFIG, "ub-1")
    prod = next(p for p in out["participants"] if p["user_id"] == "u-p1")
    check(json.dumps(out), None, expect)
    assert prod["public_fields"]["farm_name"] == "North Ridge"


# ── deal party labels ──────────────────────────────────────────────────────

@pytest.mark.parametrize("deals, shared, expect", [c for c in CASES if c.values[0]])
async def test_deal_party_labels(deals, shared, expect):
    profiles = {"u-p1": producer(shared), "ub-1": BUYER}
    with patch("app.modules.profiles.repository.get_profile_by_user",
               new=AsyncMock(side_effect=lambda uid: profiles.get(uid))):
        labels = await deals_service._party_labels(deals[0], CONFIG)
    check(json.dumps(labels), None, expect)


# ── the profile view ───────────────────────────────────────────────────────

@pytest.mark.parametrize("deals, shared, expect", CASES)
async def test_profile_view(deals, shared, expect):
    with deals_patch(deals), \
            patch.object(profiles_service.repo, "get_profile_by_id", new=AsyncMock(return_value=producer(shared))):
        res = await profiles_service.get_profile("p-1", "producer", CONFIG, current_user=BUYER_USER)
    check(json.dumps(res, default=str), res["fields"], expect)
    assert res["_intake"] is None and res["sharing"] is None


# ── the owner's sharing choices ────────────────────────────────────────────

async def test_an_owner_can_share_protected_fields():
    stored = producer()
    owner = {"_id": "u-p1", "participant_type": "producer", "role": "user"}
    update = AsyncMock(side_effect=lambda pid, changes: {**stored, **changes})
    with patch.object(profiles_service.repo, "get_profile_by_user", new=AsyncMock(return_value=stored)), \
            patch.object(profiles_service.repo, "update_profile", new=update):
        res = await profiles_service.update_sharing(owner, "producer", CONFIG, ["annual_production"])
    update.assert_awaited_once_with("p-1", {"sharing": {"on_opt_in": ["annual_production"]}})
    assert res["sharing"] == {"on_opt_in": ["annual_production"]}


@pytest.mark.parametrize("field", ["financial_notes", "farm_name", "no_such_field"])
async def test_only_protected_fields_can_be_shared(field):
    owner = {"_id": "u-p1", "participant_type": "producer", "role": "user"}
    update = AsyncMock()
    with patch.object(profiles_service.repo, "get_profile_by_user", new=AsyncMock(return_value=producer())), \
            patch.object(profiles_service.repo, "update_profile", new=update):
        with pytest.raises(AppError) as exc:
            await profiles_service.update_sharing(owner, "producer", CONFIG, [field])
    assert exc.value.status_code == 422
    update.assert_not_awaited()
