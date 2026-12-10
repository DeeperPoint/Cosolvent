"""Admin tools: assisted profiles with a one-time claim code, the demo reset, user search and
the pending AI-summary queue. Neutral agriculture fixture; the database is an in-memory fake."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.exceptions import AppError, ConflictError, ForbiddenError, register_exception_handlers
from app.core.marketplace_config import load_marketplace_config
from app.modules.admin import assisted
from app.modules.admin import router as admin_router
from app.modules.admin import service as admin_service
from app.modules.profiles import service as profiles_service

FIXTURES = Path(__file__).resolve().parents[1] / "test_config"
STAFF = {"_id": "staff-1", "role": "admin"}
FIELDS = {"farm_name": "Green Acres", "country": "Canada", "primary_crops": ["Barley"]}


@pytest.fixture
def cfg():
    return load_marketplace_config(FIXTURES / "agriculture.yaml")


@pytest.fixture
def mode(monkeypatch):
    def set_mode(value: str) -> None:
        monkeypatch.setattr(settings, "demo_mode", value)

    return set_mode


class _Users:
    """Just enough of the users collection: find_one / update_one with $set."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    async def update_one(self, query, update):
        doc = self.docs.get(str(query["_id"]))
        if doc is not None:
            doc.update(update.get("$set", {}))
        return MagicMock(modified_count=1 if doc else 0)

    def by_email(self, email):
        return next((dict(d) for d in self.docs.values() if d["email"] == email), None)


@pytest.fixture
def db():
    users = _Users()

    async def create_user(email, password_hash, participant_type, role="user"):
        doc = {"_id": f"u{len(users.docs) + 1}", "email": email, "password_hash": password_hash,
               "participant_type": participant_type, "role": role, "is_active": True}
        users.docs[doc["_id"]] = doc
        return dict(doc)

    async def find_user_by_email(email):
        return users.by_email(email)

    profiles = {}

    async def create_profile(user_id, participant_type, fields, status="active", completeness=0, **_):
        doc = {"_id": f"p-{user_id}", "user_id": user_id, "participant_type": participant_type,
               "fields": fields, "status": status}
        profiles[doc["_id"]] = doc
        return doc

    async def update_profile(pid, updates):
        profiles.setdefault(pid, {"_id": pid}).update(updates)
        return profiles[pid]

    async def upsert_synthetic(ext, participant_type, fields, completeness, *, email=None, **_):
        doc = {"_id": f"p-{ext}", "participant_type": participant_type, "fields": fields,
               "is_synthetic": True, "external_id": ext}
        profiles[doc["_id"]] = doc
        return doc, True

    with patch("app.core.database.get_collection", return_value=users), \
         patch("app.modules.auth.repository.create_user", new=create_user), \
         patch("app.modules.auth.repository.find_user_by_email", new=find_user_by_email), \
         patch("app.modules.profiles.repository.create_profile", new=create_profile), \
         patch("app.modules.profiles.repository.update_profile", new=update_profile), \
         patch("app.modules.population.repository.upsert_synthetic_profile", new=upsert_synthetic), \
         patch("app.modules.profiles.service._queue_profile_index", new=AsyncMock()), \
         patch("app.modules.activity.service.record", new=AsyncMock()):
        yield users, profiles


# ── assisted profiles ──────────────────────────────────────────────────────

async def test_production_creates_an_account_with_a_hashed_claim_code(cfg, mode, db):
    mode("off")
    users, profiles = db
    out = await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, True, " Grower@Example.com ")

    assert out["practice"] is False
    assert out["claim_expires_days"] == assisted.CLAIM_DAYS
    code = out["claim_code"]
    user = users.by_email("grower@example.com")
    assert user["password_hash"] is None
    assert user["claim_code_hash"] == assisted._hash_code(code)
    assert code not in str(user)  # only the hash is stored
    profile = profiles[out["profile_id"]]
    assert profile["status"] == "active"
    assert profile["assisted_by"] == "staff-1"


async def test_demo_saves_a_synthetic_practice_profile_without_an_account(cfg, mode, db):
    mode("showcase")
    users, profiles = db
    out = await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, True, "real@example.com")

    assert out["practice"] is True
    assert out["claim_code"] is None
    assert users.docs == {}  # no real account, whatever email was typed
    profile = profiles[out["profile_id"]]
    assert profile["is_synthetic"] is True and profile["practice"] is True


async def test_assisted_profile_needs_consent(cfg, mode, db):
    mode("off")
    with pytest.raises(AppError, match="agreed") as exc:
        await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, False, "a@example.com")
    assert exc.value.status_code == 422
    assert db[0].docs == {}


async def test_assisted_profile_works_for_any_configured_type(cfg, mode, db):
    mode("off")
    out = await assisted.create_assisted_profile(cfg, STAFF, "buyer", {"org_name": "Mill Co"}, True, "m@example.com")
    assert out["participant_type"] == "buyer"
    with pytest.raises(AppError, match="Unknown participant type"):
        await assisted.create_assisted_profile(cfg, STAFF, "nobody", {}, True, "n@example.com")


async def test_invalid_fields_are_named_by_their_labels(cfg, mode, db):
    mode("off")
    with pytest.raises(AppError, match="Farm Name"):
        await assisted.create_assisted_profile(cfg, STAFF, "producer", {"country": "Canada"}, True, "x@example.com")


async def test_production_refuses_a_missing_or_taken_email(cfg, mode, db):
    mode("off")
    with pytest.raises(AppError, match="email"):
        await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, True, None)
    await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, True, "a@example.com")
    with pytest.raises(ConflictError):
        await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, True, "a@example.com")


# ── claiming the account ───────────────────────────────────────────────────

@pytest.fixture
async def pending(cfg, mode, db):
    mode("off")
    out = await assisted.create_assisted_profile(cfg, STAFF, "producer", FIELDS, True, "g@example.com")
    return db[0], out["claim_code"]


async def test_claim_sets_the_password_and_the_code_works_once(pending):
    users, code = pending
    user = await assisted.claim_account("G@example.com", code.lower(), "a-good-password")

    stored = users.by_email("g@example.com")
    assert user["email"] == "g@example.com"
    assert stored["password_hash"]
    assert stored["claim_code_hash"] is None
    with pytest.raises(AppError, match="doesn't match"):
        await assisted.claim_account("g@example.com", code, "another-password")


async def test_expired_code_is_refused(pending):
    users, code = pending
    uid = users.by_email("g@example.com")["_id"]
    users.docs[uid]["claim_expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with pytest.raises(AppError, match="expired"):
        await assisted.claim_account("g@example.com", code, "a-good-password")
    assert users.by_email("g@example.com")["password_hash"] is None


async def test_repeated_wrong_codes_void_the_code(pending):
    users, code = pending
    for _ in range(assisted.MAX_CLAIM_FAILURES):
        with pytest.raises(AppError):
            await assisted.claim_account("g@example.com", "WRONG-CODE-0000", "a-good-password")
    with pytest.raises(AppError):
        await assisted.claim_account("g@example.com", code, "a-good-password")  # right code, too late
    assert users.by_email("g@example.com")["password_hash"] is None


async def test_claim_refuses_short_passwords_unknown_emails_and_deactivated_users(pending):
    users, code = pending
    with pytest.raises(AppError, match="at least"):
        await assisted.claim_account("g@example.com", code, "short")
    with pytest.raises(AppError, match="doesn't match"):
        await assisted.claim_account("nobody@example.com", code, "a-good-password")
    users.docs[users.by_email("g@example.com")["_id"]]["is_active"] = False
    with pytest.raises(AppError, match="doesn't match"):
        await assisted.claim_account("g@example.com", code, "a-good-password")


def test_claim_route_is_refused_in_a_demo(mode):
    from app.modules.auth.router import router as auth_router

    mode("showcase")
    app = FastAPI()
    app.include_router(auth_router, prefix="/api/auth")
    register_exception_handlers(app)
    with patch("app.modules.admin.assisted.claim_account", new=AsyncMock()) as claim:
        resp = TestClient(app).post("/api/auth/claim",
                                    json={"email": "g@example.com", "code": "X", "password": "a-good-password"})
    assert resp.status_code == 403
    claim.assert_not_called()


# ── demo reset ─────────────────────────────────────────────────────────────

async def test_demo_reset_is_refused_in_production(mode):
    mode("off")
    with patch("app.core.database.session_scope") as scope:
        with pytest.raises(ForbiddenError, match="only available in a demo"):
            await admin_router.reset_demo_activity(user=STAFF)
    scope.assert_not_called()


async def test_demo_reset_clears_activity_but_not_profiles_or_users(mode):
    mode("live")
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(rowcount=2))
    session.commit = AsyncMock()
    scope = MagicMock()
    scope.return_value.__aenter__ = AsyncMock(return_value=session)
    scope.return_value.__aexit__ = AsyncMock(return_value=False)
    with patch("app.core.database.session_scope", new=scope):
        out = await admin_router.reset_demo_activity(user=STAFF)

    statements = [str(c.args[0]) for c in session.execute.await_args_list]
    assert statements == [f"DELETE FROM {t}" for t in admin_router.DEMO_ACTIVITY_TABLES]
    assert not any(t in admin_router.DEMO_ACTIVITY_TABLES for t in ("users", "profiles", "sessions"))
    assert out["cleared"]["deals"] == 2
    session.commit.assert_awaited_once()


# ── user search and the AI-summary queue ───────────────────────────────────

USERS = [
    {"_id": "u1", "email": "ana@example.com", "role": "user", "participant_type": "producer", "is_active": True},
    {"_id": "u2", "email": "bo@example.com", "role": "admin", "participant_type": None, "is_active": True},
    {"_id": "u3", "email": "cy@example.com", "role": "user", "participant_type": "producer", "is_active": False},
]
PROFILES = {"u1": {"_id": "p1", "status": "active", "participant_type": "producer", "is_synthetic": True,
                   "assisted_by": "staff-1"},
            "u3": {"_id": "p3", "status": "active", "participant_type": "producer"}}


@pytest.fixture
def directory():
    synthetic = MagicMock()
    synthetic.find.return_value.to_list = AsyncMock(return_value=[{"user_id": "u1"}])
    with patch.object(admin_service.repo, "find_users", new=AsyncMock(return_value=USERS)), \
         patch.object(admin_service.profiles_repo, "get_profile_by_user",
                      new=AsyncMock(side_effect=lambda uid: PROFILES.get(uid))), \
         patch("app.core.database.get_collection", return_value=synthetic):
        yield


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({}, ["u1", "u2", "u3"]),
        ({"q": "BO@"}, ["u2"]),
        ({"role": "admin"}, ["u2"]),
        ({"status": "deactivated"}, ["u3"]),
        ({"status": "active"}, ["u1", "u2"]),
        ({"synthetic": True}, ["u1"]),
        ({"synthetic": False}, ["u2", "u3"]),
    ],
)
async def test_search_users_filters(directory, filters, expected):
    out = await admin_service.search_users(**filters)
    assert [u["id"] for u in out["users"]] == expected
    assert out["total"] == len(expected)


async def test_search_users_pages_and_summarises_profiles(directory):
    out = await admin_service.search_users(skip=0, limit=1)
    assert out["total"] == 3 and len(out["users"]) == 1
    assert out["users"][0]["profile"] == {"id": "p1", "status": "active", "participant_type": "producer",
                                          "is_synthetic": True, "assisted": True}
    out = await admin_service.search_users(skip=1, limit=5)
    assert out["users"][0]["profile"] is None  # an admin with no profile


async def test_pending_ai_profiles_lists_generated_drafts_of_every_type(cfg):
    by_type = {
        "producer": [{"_id": "p1", "ai_profile_status": "generated", "ai_profile_draft": "Grows barley."},
                     {"_id": "p2", "ai_profile_status": "approved", "ai_profile_draft": None}],
        "buyer": [{"_id": "b1", "ai_profile_status": "generated", "ai_profile_draft": "Buys grain.",
                   "is_synthetic": True}],
    }
    with patch.object(profiles_service.repo, "list_profiles",
                      new=AsyncMock(side_effect=lambda slug, **_: by_type.get(slug, []))):
        out = await profiles_service.list_pending_ai_profiles(cfg)

    assert {(p["profile_id"], p["participant_type"]) for p in out} == {("p1", "producer"), ("b1", "buyer")}
    assert next(p for p in out if p["profile_id"] == "b1")["is_synthetic"] is True


# ── reissuing a claim code, and the role-change switch ─────────────────────

async def test_a_lost_or_voided_code_can_be_reissued_and_the_old_one_stops(pending):
    users, old_code = pending
    uid = users.by_email("g@example.com")["_id"]
    with patch("app.modules.admin.repository.get_user", new=AsyncMock(side_effect=lambda i: users.docs.get(i))):
        out = await assisted.reissue_claim_code(uid)
    new_code = out["claim_code"]
    assert new_code != old_code
    with pytest.raises(AppError):
        await assisted.claim_account("g@example.com", old_code, "a-good-password")
    await assisted.claim_account("g@example.com", new_code, "a-good-password")


async def test_a_claimed_account_gets_no_new_code(pending, mode):
    users, code = pending
    await assisted.claim_account("g@example.com", code, "a-good-password")
    uid = users.by_email("g@example.com")["_id"]
    with patch("app.modules.admin.repository.get_user", new=AsyncMock(side_effect=lambda i: users.docs.get(i))):
        with pytest.raises(ConflictError, match="already been claimed"):
            await assisted.reissue_claim_code(uid)
        mode("showcase")
        with pytest.raises(ForbiddenError):
            await assisted.reissue_claim_code(uid)


async def test_role_changes_can_be_turned_off(cfg):
    from app.modules.admin.schemas import UserRoleUpdate

    cfg.admin.allow_role_changes = False
    with patch.object(admin_service, "update_user_role", new=AsyncMock()) as change:
        with pytest.raises(ForbiddenError, match="allow_role_changes"):
            await admin_router.update_user_role("u1", UserRoleUpdate(role="admin"), user=STAFF, config=cfg)
        change.assert_not_called()
        cfg.admin.allow_role_changes = True
        await admin_router.update_user_role("u1", UserRoleUpdate(role="admin"), user=STAFF, config=cfg)
        change.assert_awaited_once()
