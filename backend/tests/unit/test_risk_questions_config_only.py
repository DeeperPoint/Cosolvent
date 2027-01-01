"""F1: ask about risk handling with configuration only (no engine change).

A market declares one optional ``select`` field per risk factor in its profile schema, shaped by
the protection page form (MarketForge-internal ``wiki-standard/protection-page-form.md``): the
options are who carries the risk (the form's ``carried_by``), in the participant's own voice, and
the field is ``protected``, which under the ruling of 2026-12-20 means hidden from everyone else
until both sides opt in and the participant chooses to share it.

What this checks, on the machine market (``marketplace.yaml``) with two risk fields added:

* the clarify loop asks about an empty risk field, and not about one the profile already states;
* free-form intake can fill one, but only with an exact option;
* the answer is hidden from another participant on every path, including search filters;
* shared at opt-in, the counterparty reads it.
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
from app.modules.discovery import service as discovery
from app.modules.profiles import service as profiles

ROOT = Path(__file__).parent.parent.parent.parent

# Who carries it, as the participant would say it (the form's carried_by, plus "not decided").
CARRIED_BY = ["i_carry_it", "the_other_side_carries_it", "we_share_it", "it_depends_on_the_deal", "not_decided"]
RISKS = [
    {"name": "exchange_rate_risk_handling", "type": "select", "visibility": "protected",
     "label": "If the exchange rate moves between order and payment", "options": CARRIED_BY},
    {"name": "material_price_risk_handling", "type": "select", "visibility": "protected",
     "label": "If the material price moves between quote and purchase", "options": CARRIED_BY},
]
RISK_NAMES = [r["name"] for r in RISKS]


def _config() -> MarketplaceConfig:
    raw = yaml.safe_load((ROOT / "marketplace-machine-market.yaml").read_text())
    for slug in ("machine_shop", "buyer"):
        raw["profile_schemas"][slug]["sections"].append({"name": "How you handle risk", "fields": RISKS})
    # A market author may well list them as filters; the engine must still not let a stranger use them.
    raw["discovery"]["filter_fields"] = [*raw["discovery"]["filter_fields"], *RISK_NAMES]
    return MarketplaceConfig(**raw)


CONFIG = _config()
FINAL = CONFIG.story_progression.disclosure_levels[-1]
SHOP_USER = {"_id": "u-s1", "participant_type": "machine_shop", "role": "user", "has_onboarded": True}
BUYER_USER = {"_id": "ub-1", "participant_type": "buyer", "role": "user", "has_onboarded": True}
ADMIN = {"_id": "adm", "role": "admin"}


def _filled(slug: str, *, skip: tuple[str, ...] = ()) -> dict[str, Any]:
    """Every answerable field filled, so the clarify loop's next question is a risk one."""
    out: dict[str, Any] = {}
    for f in profiles._answerable_fields(CONFIG, slug):
        if f.name in skip:
            continue
        out[f.name] = (f.options[0] if f.type == "select" else [f.options[0]] if f.type == "multi_select"
                       else 1 if f.type == "number" else "x")
    return out


def shop(fields: dict[str, Any], shared: list[str] | None = None) -> dict[str, Any]:
    p = {"_id": "p-s1", "user_id": "u-s1", "participant_type": "machine_shop", "status": "active",
         "fields": fields}
    if shared:
        p["sharing"] = {"on_opt_in": shared}
    return p


def answered() -> dict[str, Any]:
    return shop({**_filled("machine_shop", skip=tuple(RISK_NAMES)), "company_name": "Shop One",
                 "exchange_rate_risk_handling": "we_share_it"})


# ── configuration only ─────────────────────────────────────────────────────

def test_the_risk_fields_need_no_engine_change():
    for slug in ("machine_shop", "buyer"):
        for name in RISK_NAMES:
            f = CONFIG.profile_schemas[slug].get_field(name)
            assert f is not None and f.visibility == "protected" and not f.required


# ── the clarify loop asks ──────────────────────────────────────────────────

async def test_clarify_asks_about_an_empty_risk_field():
    prof = shop(_filled("machine_shop", skip=tuple(RISK_NAMES)))
    with patch.object(profiles.repo, "get_profile_by_user", new=AsyncMock(return_value=prof)):
        q = await profiles.next_clarification(SHOP_USER, CONFIG)
    assert q["field"] == "exchange_rate_risk_handling" and q["options"] == CARRIED_BY


async def test_clarify_skips_a_risk_the_profile_already_states():
    prof = shop(_filled("machine_shop", skip=("material_price_risk_handling",)))
    with patch.object(profiles.repo, "get_profile_by_user", new=AsyncMock(return_value=prof)):
        q = await profiles.next_clarification(SHOP_USER, CONFIG)
    assert q["field"] == "material_price_risk_handling"


async def test_clarify_is_complete_once_every_risk_is_answered():
    prof = shop(_filled("machine_shop"))
    with patch.object(profiles.repo, "get_profile_by_user", new=AsyncMock(return_value=prof)):
        q = await profiles.next_clarification(SHOP_USER, CONFIG)
    assert q["complete"] is True


# ── intake fills one, only with an exact option ────────────────────────────

@pytest.mark.parametrize("value, applied", [
    ("we_share_it", True),
    ("we split any currency swing 50/50", False),   # loose words are reported, not written
])
async def test_intake_fills_a_risk_field_only_with_an_exact_option(value, applied):
    prof = shop(_filled("machine_shop", skip=tuple(RISK_NAMES)))
    extracted = {"exchange_rate_risk_handling": {"value": value, "confidence": 0.9, "source": "we split it"}}
    with patch.object(profiles.repo, "get_profile_by_user", new=AsyncMock(return_value=prof)), \
            patch("app.modules.profiles.ai_extraction.extract_fields_from_document", new=AsyncMock(return_value=extracted)), \
            patch.object(profiles.repo, "update_profile", new=AsyncMock()), \
            patch.object(profiles, "_queue_profile_index", new=AsyncMock()):
        out = await profiles.extract_from_prose(SHOP_USER, "We split any currency swing.", CONFIG)
    assert ("exchange_rate_risk_handling" in out["applied"]) is applied
    assert any(r["field"] == "exchange_rate_risk_handling" for r in out["rejected"]) is not applied


# ── hidden from everyone else ──────────────────────────────────────────────

def _search_patches(p: dict[str, Any]):
    return (patch.object(discovery.repo, "search_profiles", new=AsyncMock(return_value=[p])),
            patch.object(discovery.repo, "count_profiles", new=AsyncMock(return_value=1)))


async def test_another_participant_never_reads_the_answer():
    a, b = _search_patches(answered())
    with a, b:
        found = await discovery.search(CONFIG, viewer=BUYER_USER)
        listed = await discovery.list_type(CONFIG, "machine_shop", viewer=BUYER_USER)
    with patch.object(profiles.repo, "get_profile_by_id", new=AsyncMock(return_value=answered())):
        viewed = await profiles.get_profile("p-s1", "machine_shop", CONFIG, current_user=BUYER_USER)
    for res in (found, listed, viewed):
        assert "we_share_it" not in json.dumps(res, default=str)


@pytest.mark.parametrize("viewer", [BUYER_USER, None], ids=["signed-in", "signed-out"])
async def test_a_stranger_cannot_filter_on_a_risk_answer(viewer):
    # Who comes back from a filter on a hidden field would tell its value.
    a, b = _search_patches(answered())
    with a, b, pytest.raises(AppError, match="must be public"):
        await discovery.search(CONFIG, filters={"exchange_rate_risk_handling": "we_share_it"}, viewer=viewer)


async def test_an_admin_can_still_filter_on_it():
    a, b = _search_patches(answered())
    with a, b:
        res = await discovery.search(CONFIG, filters={"exchange_rate_risk_handling": "we_share_it"}, viewer=ADMIN)
    assert res["results"]


async def test_a_signed_in_stranger_can_still_filter_on_a_public_field():
    a, b = _search_patches(answered())
    with a, b:
        res = await discovery.search(CONFIG, filters={"country": "canada"}, viewer=BUYER_USER)
    assert "results" in res


# ── shared at opt-in ───────────────────────────────────────────────────────

def _deal(level: str) -> dict[str, Any]:
    return {"_id": "d1", "status": "active", "disclosure_level": level, "parties": [
        {"user_id": "ub-1", "participant_type": "buyer", "role": "principal", "status": "active"},
        {"user_id": "u-s1", "participant_type": "machine_shop", "role": "principal", "status": "active"}]}


@pytest.mark.parametrize("shared, sees", [(None, False), (["exchange_rate_risk_handling"], True)],
                         ids=["opted-in-not-shared", "opted-in-and-shared"])
async def test_the_counterparty_reads_it_only_once_shared_at_opt_in(shared, sees):
    prof = {**answered(), **({"sharing": {"on_opt_in": shared}} if shared else {})}
    with patch("app.modules.deals.repository.list_deals_for_user", new=AsyncMock(return_value=[_deal(FINAL)])), \
            patch.object(profiles.repo, "get_profile_by_id", new=AsyncMock(return_value=prof)):
        viewed = await profiles.get_profile("p-s1", "machine_shop", CONFIG, current_user=BUYER_USER)
    assert (viewed["fields"].get("exchange_rate_risk_handling") == "we_share_it") is sees
