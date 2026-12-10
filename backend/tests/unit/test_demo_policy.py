"""Demo or production, never both (app/core/demo_policy.py).

A demo deployment (DEMO_MODE showcase/live/full) runs on synthetic people only: no real
accounts, no participant uploads, no own-words intake, synthetic populations only. A
production deployment (DEMO_MODE=off) is the reverse. Admins keep their tools in both.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core import demo_policy
from app.core.config import Settings, settings
from app.core.dependencies import get_config, get_current_user, require_admin
from app.core.exceptions import ForbiddenError, NotFoundError, register_exception_handlers
from app.core.marketplace_config import load_marketplace_config

FIXTURES = Path(__file__).resolve().parents[1] / "test_config"
PARTICIPANT = {"_id": "u1", "participant_type": "producer", "role": "user"}
ADMIN = {"_id": "a1", "role": "admin"}
DEMO_MODES = ["showcase", "live", "full"]


@pytest.fixture
def mode(monkeypatch):
    def set_mode(value: str) -> None:
        monkeypatch.setattr(settings, "demo_mode", value)

    return set_mode


# ── the policy itself ────────────────────────────────────────────


@pytest.mark.parametrize("value,demo", [("off", False), ("showcase", True), ("live", True), ("full", True)])
def test_off_is_production_every_other_mode_is_a_demo(mode, value, demo):
    mode(value)
    assert demo_policy.is_demo() is demo


def test_an_unknown_demo_mode_fails_at_startup():
    with pytest.raises(ValidationError):
        Settings(demo_mode="production")


def test_a_demo_refuses_real_information_from_participants_but_not_staff(mode):
    mode("live")
    with pytest.raises(ForbiddenError):
        demo_policy.refuse_in_demo("uploaded files", PARTICIPANT)
    with pytest.raises(ForbiddenError):
        demo_policy.refuse_in_demo("a description in your own words")  # anonymous caller
    demo_policy.refuse_in_demo("uploaded files", ADMIN)  # staff: allowed
    mode("off")
    demo_policy.refuse_in_demo("uploaded files", PARTICIPANT)  # production: allowed


def test_messages_are_market_neutral():
    for text in (demo_policy.NO_REAL_ACCOUNTS, demo_policy.NO_REAL_INFORMATION):
        assert "jobseeker" not in text.lower() and "employer" not in text.lower()


@pytest.mark.parametrize("value", DEMO_MODES)
def test_population_mode_must_match_the_deployment(mode, value):
    mode(value)
    assert demo_policy.population_mode() == "demo"
    assert demo_policy.population_mode_allowed("demo") is True
    assert demo_policy.population_mode_allowed("production") is False
    mode("off")
    assert demo_policy.population_mode() == "production"
    assert demo_policy.population_mode_allowed("demo") is False
    assert demo_policy.population_mode_allowed("production") is True


def test_a_demo_never_opens_self_service_signup_or_applications(mode, monkeypatch):
    from app.modules.auth import signup_policy

    monkeypatch.setattr(settings, "allow_public_signup", True)
    monkeypatch.setattr(settings, "allow_public_application", True)
    mode("live")
    assert signup_policy.public_signup_allowed(MagicMock()) is False
    assert signup_policy.public_application_allowed(MagicMock()) is False
    mode("off")
    assert signup_policy.public_signup_allowed(MagicMock()) is True
    assert signup_policy.public_application_allowed(MagicMock()) is True


# ── auth ─────────────────────────────────────────────────────────


@pytest.fixture
def auth_client() -> TestClient:
    from app.modules.auth.router import router

    app = FastAPI()
    register_exception_handlers(app)
    cfg = MagicMock()
    cfg.auth.allow_public_signup = True
    app.include_router(router, prefix="/api/auth")
    app.dependency_overrides[get_config] = lambda: cfg
    return TestClient(app)


def test_signup_is_refused_in_a_demo(mode, auth_client):
    mode("live")
    with patch("app.modules.auth.router.service.signup", new=AsyncMock()) as signup:
        r = auth_client.post(
            "/api/auth/signup",
            json={"email": "a@example.com", "password": "long-enough-pass!", "participant_type": "producer"},
        )
    assert r.status_code == 403
    assert "synthetic" in r.json()["detail"]
    signup.assert_not_called()


def _profile(pid: str, synthetic: bool) -> dict:
    return {"_id": pid, "user_id": f"user-{pid}", "is_synthetic": synthetic, "fields": {}}


@pytest.fixture
def personas(monkeypatch):
    from app.modules.auth import service
    from app.modules.profiles import repository as profiles_repo

    monkeypatch.setattr(
        profiles_repo,
        "list_profiles",
        AsyncMock(return_value=[_profile("s1", True), _profile("s2", True), _profile("r1", False)]),
    )
    monkeypatch.setattr(
        service.repo, "find_user_by_id",
        AsyncMock(side_effect=lambda uid: {**PARTICIPANT, "_id": uid, "email": f"{uid}@x"}),
    )
    monkeypatch.setattr(service.repo, "create_session", AsyncMock(return_value="tok"))
    cfg = MagicMock()
    cfg.get_type.return_value = object()
    return service, cfg


async def test_a_specific_persona_can_be_chosen(personas):
    service, cfg = personas
    result = await service.assign_demo_persona("producer", cfg, "s2")
    assert result["persona"]["profile_id"] == "s2"


async def test_a_real_participant_can_never_be_chosen_as_a_persona(personas):
    service, cfg = personas
    with pytest.raises(NotFoundError):
        await service.assign_demo_persona("producer", cfg, "r1")


async def test_persona_is_random_among_synthetic_when_none_is_chosen(personas):
    service, cfg = personas
    for _ in range(10):
        result = await service.assign_demo_persona("producer", cfg)
        assert result["persona"]["profile_id"] in {"s1", "s2"}


# ── own-words intake and uploads ─────────────────────────────────


@pytest.fixture
def profiles_client() -> TestClient:
    from app.modules.profiles.router import router

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api/profiles")
    app.dependency_overrides[get_current_user] = lambda: PARTICIPANT
    app.dependency_overrides[get_config] = lambda: load_marketplace_config(FIXTURES / "agriculture.yaml")
    return TestClient(app)


@pytest.mark.parametrize("value", DEMO_MODES)
def test_own_words_intake_is_refused_in_a_demo(mode, profiles_client, value):
    mode(value)
    text = {"text": "I run a small family farm growing organic barley in Alberta."}
    with patch("app.modules.profiles.router.service.extract_from_prose", new=AsyncMock()) as extract:
        assert profiles_client.post("/api/profiles/producer/me/extract", json=text).status_code == 403
        assert profiles_client.post("/api/profiles/producer/register/extract", json=text).status_code == 403
    extract.assert_not_called()


def test_own_words_intake_stays_open_in_production(mode, profiles_client):
    mode("off")
    with patch(
        "app.modules.profiles.router.service.extract_from_prose", new=AsyncMock(return_value={"ok": True})
    ):
        r = profiles_client.post(
            "/api/profiles/producer/me/extract",
            json={"text": "I run a small family farm growing organic barley in Alberta."},
        )
    assert r.status_code == 200


async def test_participant_uploads_are_refused_in_a_demo(mode, monkeypatch):
    from app.modules.files import service

    store = AsyncMock()
    monkeypatch.setattr(service.storage, "upload_fileobj", store)
    mode("live")
    cfg = load_marketplace_config(FIXTURES / "agriculture.yaml")
    with pytest.raises(ForbiddenError):
        await service.upload_file_stream(PARTICIPANT, cfg, BytesIO(b"x"), "a.pdf", "application/pdf", 1)
    with pytest.raises(ForbiddenError):
        await service.upload_file_for_application("app1", cfg, BytesIO(b"x"), "a.pdf", "application/pdf", 1)
    store.assert_not_called()


# ── population import ────────────────────────────────────────────


@pytest.fixture
def population_client(monkeypatch) -> tuple[TestClient, AsyncMock]:
    from app.modules.population import router as population_router
    from app.modules.population.schemas import PopulationImportResult

    importer = AsyncMock(side_effect=lambda cfg, recs, mode, do_index: PopulationImportResult(mode=mode, total=len(recs)))
    monkeypatch.setattr(population_router, "import_population", importer)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(population_router.router, prefix="/api/admin/population")
    app.dependency_overrides[require_admin] = lambda: ADMIN
    app.dependency_overrides[get_config] = lambda: MagicMock()
    return TestClient(app), importer


RECORD = {"participant_type": "producer", "external_id": "x1", "fields": {}}


@pytest.mark.parametrize(
    "deployment,requested,allowed",
    [("live", "demo", True), ("live", "production", False), ("off", "production", True), ("off", "demo", False)],
)
def test_population_import_mode_must_match_the_deployment(mode, population_client, deployment, requested, allowed):
    client, importer = population_client
    mode(deployment)
    r = client.post("/api/admin/population/import", json={"records": [RECORD], "mode": requested})
    assert (r.status_code == 200) is allowed
    assert importer.called is allowed
    if not allowed:
        assert "never mixed" in r.json()["detail"]


@pytest.mark.parametrize("deployment,expected", [("live", "demo"), ("off", "production")])
def test_population_file_defaults_to_the_deployment_mode(mode, population_client, deployment, expected):
    client, importer = population_client
    mode(deployment)
    r = client.post(
        "/api/admin/population/import-file?index=false",
        files={"file": ("population.json", b'[{"participant_type": "producer", "external_id": "x1", "fields": {}}]')},
    )
    assert r.status_code == 200, r.text
    assert importer.call_args.kwargs["mode"] == expected


# ── what the frontend is told ────────────────────────────────────


@pytest.mark.parametrize("value,demo", [("off", False), ("live", True)])
def test_capabilities(mode, value, demo):
    mode(value)
    caps = demo_policy.capabilities()
    assert caps["synthetic_only"] is demo
    assert caps["persona_sign_in"] is demo
    assert caps["real_accounts"] is caps["participant_uploads"] is caps["own_words_intake"] is (not demo)


@pytest.mark.parametrize("value,demo", [("off", False), ("full", True)])
async def test_mode_endpoint_reports_synthetic_only(mode, value, demo):
    import app.main as main

    app = FastAPI()
    main._register_routers(app)
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/mode")
    mode(value)
    body = await endpoint()
    assert body["demo_mode"] == value
    assert body["synthetic_only"] is demo
    assert body["real_accounts"] is (not demo)
