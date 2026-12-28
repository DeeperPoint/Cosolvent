"""What a deal principal can read of a facilitator candidate, on every path that returns one.

Each path is run through the real router and service, with the database, the vector store and the
embedding call replaced. Market: tests/test_config/talent.yaml, whose facilitator type is
``recruiter``; the test gives a recruiter one public, one protected and one private field, and
makes its availability fields private, so a leak shows as a value that should not be there. A
candidate has opted in to nothing, so only the public field may show.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.dependencies import get_config, get_current_user, get_optional_user
from app.core.exceptions import register_exception_handlers
from app.core.marketplace_config import FieldDefinition, load_marketplace_config
from app.modules.ai import embedding_client
from app.modules.deals import repository as deals_repo
from app.modules.deals import router as deals_router
from app.modules.deals import service as deals_service
from app.modules.discovery import vector_service
from app.modules.profiles import repository as profiles_repo


def _config():
    config = load_marketplace_config(Path(__file__).resolve().parents[1] / "test_config" / "talent.yaml")
    section = config.profile_schemas["recruiter"].sections[0]
    section.fields += [
        FieldDefinition(name="company_name", label="Company", type="text", visibility="public"),
        FieldDefinition(name="fee_band", label="Fee band", type="text", visibility="protected"),
        FieldDefinition(name="internal_notes", label="Notes", type="text", visibility="private"),
        FieldDefinition(name="queue_depth", label="Queue", type="number", visibility="private"),
        FieldDefinition(name="available_from", label="From", type="date", visibility="private"),
    ]
    return config


CONFIG = _config()
FIRST_LEVEL = CONFIG.story_progression.disclosure_levels[0]

RECRUITER = {
    "_id": "p-rec", "user_id": "u-rec", "participant_type": "recruiter", "status": "active",
    "fields": {"agency_name": "Northline", "company_name": "Northline Talent", "fee_band": "B",
               "internal_notes": "SECRET", "queue_depth": 3, "available_from": "2027-01-04"},
}
CANDIDATE = {
    "_id": "p-cand", "user_id": "u-cand", "participant_type": "candidate", "status": "active",
    "fields": {"full_name": "Ada", "salary_expectation": 99000},
}
PROFILES = {"p-rec": RECRUITER, "p-cand": CANDIDATE}
PRIVATE = ("internal_notes", "queue_depth", "available_from")


def make_deal(deal_id, **extra):
    return {"_id": deal_id, "status": "active", "disclosure_level": FIRST_LEVEL,
            "parties": [{"user_id": u, "role": "principal", "status": "active"} for u in ("u-a", "u-b")],
            **extra}


@pytest.fixture
def deals():
    return {"d1": make_deal("d1")}


@pytest.fixture
def api(monkeypatch, deals):
    def fake(module, name, fn):
        monkeypatch.setattr(module, name, AsyncMock(side_effect=fn))

    fake(profiles_repo, "get_profile_by_user",
         lambda uid: next((p for p in PROFILES.values() if p["user_id"] == uid), None))
    fake(profiles_repo, "list_profiles", lambda slug, **kw: [p for p in PROFILES.values() if p["participant_type"] == slug])
    fake(deals_repo, "get_deal", lambda did: deals.get(did))
    fake(deals_repo, "update_deal", lambda did, changes: deals[did].update(changes))
    fake(deals_repo, "list_deals_for_user",
         lambda uid: [d for d in deals.values() if any(p["user_id"] == uid for p in d["parties"])])
    for name in ("list_versions", "list_responses_for_deal", "list_consents_for_deal"):
        fake(deals_repo, name, lambda deal_id: [])
    fake(embedding_client, "get_embedding", lambda text: [0.1])

    def vector_hits(embedding, participant_types, limit):
        return [{"id": p["_id"], "score": 0.9, "profile": p}
                for p in PROFILES.values() if p["participant_type"] in participant_types]
    fake(vector_service, "search_profile_vectors_strict", vector_hits)

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(deals_router.router, prefix="/api/deals")
    app.dependency_overrides[get_config] = lambda: CONFIG
    user = {"_id": "u-a", "participant_type": "employer", "role": "user", "status": "active", "has_onboarded": True}
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_optional_user] = lambda: user
    return TestClient(app)


def assert_sealed(candidate):
    fields = candidate["fields"]
    for name in PRIVATE:
        assert name not in fields, name
    assert fields["company_name"] == "Northline Talent"     # public
    assert "fee_band" not in fields                          # protected: hidden until both opt in
    # Availability is worked out from the visible fields, and both of its inputs are private here.
    assert "availability" not in candidate


# ── the search route ───────────────────────────────────────────────────────

@pytest.mark.parametrize("name", [None, "northline"])
def test_search_returns_only_visible_fields(api, name):
    body = {"role_type": "recruiter", **({"name": name} if name else {})}
    response = api.post("/api/deals/d1/facilitators/search", json=body)
    assert response.status_code == 200, response.text
    candidates = response.json()["candidates"]
    assert len(candidates) == 1
    assert_sealed(candidates[0])


@pytest.mark.parametrize("role_type", ["candidate", "employer", "nobody"])
def test_search_refuses_a_type_that_is_not_a_facilitator(api, role_type):
    response = api.post("/api/deals/d1/facilitators/search", json={"role_type": role_type})
    assert response.status_code == 400
    assert "not a facilitator type" in response.text


@pytest.mark.parametrize("name", [None, "ada"])
def test_search_never_returns_another_types_private_fields(api, name):
    body = {"role_type": "candidate", **({"name": name} if name else {})}
    assert "99000" not in api.post("/api/deals/d1/facilitators/search", json=body).text


async def test_name_search_does_not_match_a_hidden_company_name(monkeypatch):
    config = _config()
    company = config.profile_schemas["recruiter"].get_field("company_name")
    monkeypatch.setattr(company, "visibility", "private")
    monkeypatch.setattr(profiles_repo, "list_profiles", AsyncMock(return_value=[RECRUITER]))
    assert await deals_service.search_facilitators_by_name("recruiter", "northline", config) == []


# ── candidates stored on a deal ────────────────────────────────────────────

async def test_autofill_stores_only_visible_fields(api, deals):
    deals["d2"] = make_deal("d2", facilitator_slots=[{"role_type": "recruiter", "status": "needed"}])
    await deals_service._autofill_facilitator_candidates(deals["d2"], CONFIG)
    stored = deals["d2"]["facilitator_slots"][0]["candidates"]
    assert len(stored) == 1
    assert_sealed(stored[0])


async def test_autofill_skips_a_slot_whose_type_is_not_a_facilitator(api, deals):
    deals["d3"] = make_deal("d3", facilitator_slots=[{"role_type": "candidate", "status": "needed"}])
    await deals_service._autofill_facilitator_candidates(deals["d3"], CONFIG)
    assert "candidates" not in deals["d3"]["facilitator_slots"][0]


def _stored_before_the_fix():
    """A slot as earlier code stored it: the candidate's whole record, with availability."""
    return [{"role_type": "recruiter", "status": "searching", "candidates": [
        {"profile_id": "p-rec", "user_id": "u-rec", "score": 0.9, "fields": dict(RECRUITER["fields"]),
         "availability": {"queue_depth": 3}}]}]


def test_deal_view_filters_candidates_stored_before_the_fix(api, deals):
    deals["d4"] = make_deal("d4", facilitator_slots=_stored_before_the_fix())
    response = api.get("/api/deals/d4")
    assert response.status_code == 200, response.text
    assert_sealed(response.json()["facilitator_slots"][0]["candidates"][0])
    # The stored record itself is not rewritten by a read.
    assert deals["d4"]["facilitator_slots"][0]["candidates"][0]["fields"]["internal_notes"] == "SECRET"


def test_deal_list_filters_candidates_stored_before_the_fix(api, deals):
    deals["d5"] = make_deal("d5", facilitator_slots=_stored_before_the_fix())
    response = api.get("/api/deals")
    assert response.status_code == 200, response.text
    listed = next(d for d in response.json() if d["id"] == "d5")
    assert_sealed(listed["facilitator_slots"][0]["candidates"][0])
    assert "SECRET" not in response.text


def test_deal_without_slots_is_returned_without_them(api):
    listed = api.get("/api/deals").json()
    assert "facilitator_slots" not in next(d for d in listed if d["id"] == "d1")


# ── assigning a facilitator ────────────────────────────────────────────────

@pytest.fixture
def notified(monkeypatch):
    sent = AsyncMock()
    monkeypatch.setattr(deals_service, "_notify", sent)
    return sent


def test_assigning_an_active_facilitator_of_the_slot_type_works(api, deals, notified):
    response = api.post("/api/deals/d1/facilitators",
                        json={"role_type": "recruiter", "status": "confirmed", "user_id": "u-rec"})
    assert response.status_code == 200, response.text
    assert deals["d1"]["facilitator_slots"] == [
        {"role_type": "recruiter", "status": "confirmed", "user_id": "u-rec", "note": None}]
    joined = [p for p in deals["d1"]["parties"] if p["user_id"] == "u-rec"]
    assert joined and joined[0]["status"] == "pending_audience_consent"
    notified.assert_awaited_once()


def test_a_slot_can_be_waived_without_naming_anyone(api, deals, notified):
    response = api.post("/api/deals/d1/facilitators", json={"role_type": "recruiter", "status": "waived"})
    assert response.status_code == 200, response.text
    assert deals["d1"]["facilitator_slots"][0]["status"] == "waived"


@pytest.mark.parametrize("role_type", ["candidate", "employer", "nobody"])
def test_assigning_refuses_a_type_that_is_not_a_facilitator(api, deals, notified, role_type):
    response = api.post("/api/deals/d1/facilitators", json={"role_type": role_type, "status": "waived"})
    assert response.status_code == 400
    assert "not a facilitator type" in response.text
    assert "facilitator_slots" not in deals["d1"]


@pytest.mark.parametrize("user_id", ["u-cand", "u-nobody"])
def test_assigning_refuses_someone_who_is_not_that_facilitator(api, deals, notified, user_id):
    before = [dict(p) for p in deals["d1"]["parties"]]
    response = api.post("/api/deals/d1/facilitators",
                        json={"role_type": "recruiter", "status": "confirmed", "user_id": user_id})
    assert response.status_code == 400
    assert deals["d1"]["parties"] == before
    assert "facilitator_slots" not in deals["d1"]
    notified.assert_not_awaited()


def test_assigning_refuses_a_facilitator_whose_profile_is_not_active(api, deals, notified, monkeypatch):
    monkeypatch.setitem(PROFILES, "p-rec", {**RECRUITER, "status": "suspended"})
    response = api.post("/api/deals/d1/facilitators",
                        json={"role_type": "recruiter", "status": "confirmed", "user_id": "u-rec"})
    assert response.status_code == 400
    assert not any(p["user_id"] == "u-rec" for p in deals["d1"]["parties"])
