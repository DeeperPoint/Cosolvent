"""The one filter (engine/visibility_engine.py): every row of the owner's ruling of 2026-12-20."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from app.core.marketplace_config import FieldDefinition, load_marketplace_config
from app.engine.visibility_engine import Viewer, relation_to, relations_to, visible_fields

FIXTURES = Path(__file__).parent.parent / "test_config"


def _config():
    cfg = load_marketplace_config(FIXTURES / "agriculture.yaml")
    cfg.profile_schemas["producer"].sections[0].fields.append(
        FieldDefinition(name="contact_email", label="Email", type="text", visibility="protected", reveal="contact"))
    return cfg


CONFIG = _config()
FIELDS = {
    "farm_name": "Valley Farms",          # public
    "annual_production": 5000,            # protected
    "contact_email": "a@valley.example",  # protected, reveal: contact
    "financial_notes": "SECRET",          # private
    "not_in_schema": "STRAY",
}


def profile(**extra):
    return {"participant_type": "producer", "fields": dict(FIELDS), **extra}


# ── visible_fields ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("relation", ["owner", "admin"])
def test_owner_and_admin_see_everything(relation):
    assert visible_fields(CONFIG, profile(), relation) == FIELDS


def test_anyone_else_sees_public_fields_only():
    assert visible_fields(CONFIG, profile(), "other") == {"farm_name": "Valley Farms"}


def test_a_revealed_counterparty_also_sees_contact_fields():
    assert visible_fields(CONFIG, profile(), "counterparty_revealed") == {
        "farm_name": "Valley Farms", "contact_email": "a@valley.example"}


def test_a_revealed_counterparty_sees_what_the_owner_shared_and_never_a_private_field():
    shared = profile(sharing={"on_opt_in": ["annual_production", "financial_notes", "not_in_schema"]})
    assert visible_fields(CONFIG, shared, "counterparty_revealed") == {
        "farm_name": "Valley Farms", "contact_email": "a@valley.example", "annual_production": 5000}


def test_sharing_does_nothing_before_opt_in():
    shared = profile(sharing={"on_opt_in": ["annual_production"]})
    assert visible_fields(CONFIG, shared, "other") == {"farm_name": "Valley Farms"}


def test_a_type_with_no_schema_shows_nothing():
    assert visible_fields(CONFIG, {"participant_type": "unknown", "fields": FIELDS}, "other") == {}
    assert visible_fields(CONFIG, {"participant_type": "unknown", "fields": FIELDS}, "counterparty_revealed") == {}


def test_a_private_field_cannot_be_marked_for_reveal():
    with pytest.raises(ValidationError, match="private field is never shown"):
        FieldDefinition(name="x", label="X", type="text", visibility="private", reveal="contact")


# ── relations_to ───────────────────────────────────────────────────────────

FINAL = CONFIG.story_progression.disclosure_levels[-1]
FIRST = CONFIG.story_progression.disclosure_levels[0]


def deal(level, users=("me", "them"), **status):
    return {"_id": "d", "disclosure_level": level, "parties": [
        {"user_id": u, "role": "principal", "status": status.get(u, "active")} for u in users]}


async def relations(viewer, owners, deals):
    with patch("app.modules.deals.repository.list_deals_for_user", new=AsyncMock(return_value=deals)) as m:
        out = await relations_to(viewer, owners, CONFIG)
    return out, m


async def test_signed_out_is_other_to_everyone():
    out, m = await relations(Viewer(), ["a", "b"], [])
    assert out == {"a": "other", "b": "other"}
    m.assert_not_awaited()


async def test_an_admin_is_admin_to_everyone():
    out, _ = await relations(Viewer(user_id="adm", is_admin=True), ["a"], [])
    assert out == {"a": "admin"}


async def test_owner_of_their_own_profile():
    out, m = await relations(Viewer(user_id="me"), ["me"], [])
    assert out == {"me": "owner"}
    m.assert_not_awaited()


@pytest.mark.parametrize("deals, expected", [
    ([], "other"),                                            # no deal
    ([deal(FIRST)], "other"),                                 # a deal short of double opt-in
    ([deal(FINAL)], "counterparty_revealed"),                 # both opted in
    ([deal(FIRST), deal(FINAL)], "counterparty_revealed"),    # opted in on one of their deals
    ([deal(FINAL, them="exited")], "other"),                  # they left it
    ([deal(FINAL, me="pending_audience_consent")], "other"),  # not yet admitted
    ([deal(FINAL, users=("me", "someone_else"))], "other"),   # a deal with somebody else
])
async def test_revealed_only_when_both_are_active_on_a_deal_at_the_final_level(deals, expected):
    out, _ = await relations(Viewer(user_id="me"), ["them"], deals)
    assert out == {"them": expected}


async def test_many_owners_cost_one_deals_lookup():
    out, m = await relations(Viewer(user_id="me"), ["them", "x", "y", "me"], [deal(FINAL)])
    assert out == {"them": "counterparty_revealed", "x": "other", "y": "other", "me": "owner"}
    assert m.await_count == 1


async def test_relation_to_one_owner():
    with patch("app.modules.deals.repository.list_deals_for_user", new=AsyncMock(return_value=[deal(FINAL)])):
        assert await relation_to(Viewer(user_id="me"), "them", CONFIG) == "counterparty_revealed"


def test_viewer_of_a_user_record():
    assert Viewer.of(None) == Viewer()
    assert Viewer.of({"_id": "u1", "role": "user"}) == Viewer(user_id="u1")
    assert Viewer.of({"_id": "u2", "role": "admin"}) == Viewer(user_id="u2", is_admin=True)
