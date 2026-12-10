"""Conversations: one per pair, the introduction kept on a pending request, people shown
with their non-private summary fields, files shared only by their owner, and admins told
when an application is waiting for review. Neutral agriculture fixture (buyer -> producer,
requires approval)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from app.core.exceptions import ForbiddenError
from app.core.marketplace_config import MarketplaceConfig, load_marketplace_config
from app.modules.communication import service as comm_service
from app.modules.profiles import service as profiles_service

FIXTURES = Path(__file__).resolve().parent.parent / "test_config"

BUYER = {"_id": "u1", "participant_type": "buyer", "has_onboarded": True}
PRODUCER = {"_id": "u2", "participant_type": "producer", "has_onboarded": True}

PRODUCER_PROFILE = {
    "_id": "3f9a21aa-0000-0000-0000-000000000000",
    "user_id": "u2",
    "is_synthetic": True,
    "fields": {
        "farm_name": "Green Acres",
        "country": "Canada",
        "primary_crops": ["Barley"],
        "financial_notes": "secret",
    },
}


def _agri(summary: dict | None = None) -> MarketplaceConfig:
    cfg = load_marketplace_config(FIXTURES / "agriculture.yaml")
    if summary is not None:
        cfg.communication.summary_fields = summary
    return cfg


@pytest.fixture
def repo():
    with patch("app.modules.communication.service.repo") as mock:
        mock.find_latest_conversation_between = AsyncMock(return_value=None)
        mock.create_conversation = AsyncMock(
            return_value={"_id": "c-new", "status": "pending", "participants": []}
        )
        mock.create_message = AsyncMock(return_value={"_id": "m1"})
        mock.update_conversation = AsyncMock(side_effect=lambda cid, upd: {"_id": cid, "participants": [], **upd})
        yield mock


@pytest.fixture
def env():
    notify = AsyncMock()
    with patch("app.modules.auth.repository.find_user_by_id", new=AsyncMock(return_value=PRODUCER)), \
         patch("app.modules.notifications.service.create_notification", new=notify), \
         patch("app.modules.profiles.repository.get_profile_by_user", new=AsyncMock(return_value=None)):
        yield notify


# ── one conversation per pair ─────────────────────────────────────────────

@pytest.mark.parametrize("status", ["pending", "active", "rejected"])
async def test_existing_open_conversation_is_returned_as_is(repo, env, status):
    repo.find_latest_conversation_between.return_value = {"_id": "c-old", "status": status, "participants": []}

    result = await comm_service.create_conversation(BUYER, "u2", "hello again", _agri())

    assert result["id"] == "c-old"
    assert result["status"] == status
    repo.create_conversation.assert_not_called()
    repo.create_message.assert_not_called()
    env.assert_not_called()


async def test_closed_conversation_is_reopened_as_a_new_request(repo, env):
    repo.find_latest_conversation_between.return_value = {"_id": "c-old", "status": "closed", "participants": []}

    result = await comm_service.create_conversation(BUYER, "u2", "picking this up", _agri())

    assert result["id"] == "c-old"
    assert result["status"] == "pending"
    repo.update_conversation.assert_awaited_once_with(
        "c-old", {"status": "pending", "initiator_id": "u1", "rule_key": "buyer->producer"}
    )
    repo.create_conversation.assert_not_called()
    repo.create_message.assert_awaited_once_with(conversation_id="c-old", sender_id="u1",
                                                 content="picking this up")
    env.assert_awaited_once()
    assert env.await_args.kwargs["notification_type"] == "chat_request"


async def test_pending_request_keeps_its_introduction(repo, env):
    result = await comm_service.create_conversation(BUYER, "u2", "Hi, about your barley", _agri())

    assert result["id"] == "c-new"
    repo.create_message.assert_awaited_once_with(conversation_id="c-new", sender_id="u1",
                                                 content="Hi, about your barley")


# ── people in the conversation ────────────────────────────────────────────

async def test_participants_show_type_ref_and_summary_fields_only():
    cfg = _agri({"producer": ["primary_crops", "country"]})
    conv = {"id": "c1", "participants": [{"user_id": "u2", "participant_type": "producer"},
                                         {"user_id": "u1", "participant_type": "buyer"}]}

    async def profile_for(uid):
        return PRODUCER_PROFILE if uid == "u2" else None

    with patch("app.modules.profiles.repository.get_profile_by_user", new=profile_for):
        out = await comm_service._with_people(conv, cfg, "u1")

    producer, buyer = out["participants"]
    assert producer["type_label"] == cfg.get_type("producer").name.lower()
    assert producer["ref"] == "PR-3F9A21"
    assert producer["is_synthetic"] is True
    assert producer["public_fields"] == {"primary_crops": ["Barley"], "country": "Canada"}
    assert "secret" not in str(out)
    assert "Green Acres" not in str(out)  # not listed in summary_fields
    assert buyer["type_label"] == cfg.get_type("buyer").name.lower()
    assert "public_fields" not in buyer  # no profile


def test_private_field_cannot_be_a_summary_field(tmp_path):
    raw = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
    raw["communication"]["summary_fields"] = {"producer": ["financial_notes"]}
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(Exception, match="private"):
        load_marketplace_config(path)


def test_unknown_summary_field_is_rejected(tmp_path):
    raw = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
    raw["communication"]["summary_fields"] = {"producer": ["no_such_field"]}
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(Exception, match="not a field"):
        load_marketplace_config(path)


# ── sharing files ─────────────────────────────────────────────────────────

async def test_share_assets_refuses_someone_elses_file_and_posts_nothing(repo):
    repo.get_conversation = AsyncMock(return_value={
        "_id": "c1", "status": "active",
        "participants": [{"user_id": "u1"}, {"user_id": "u2"}],
    })
    files = {"mine": {"_id": "mine", "user_id": "u1"}, "theirs": {"_id": "theirs", "user_id": "u2"}}
    with patch("app.modules.files.repository.get_file", new=AsyncMock(side_effect=files.get)):
        with pytest.raises(ForbiddenError, match="your own files"):
            await comm_service.share_assets("c1", BUYER, ["mine", "theirs"])
    repo.create_message.assert_not_called()


async def test_share_assets_posts_one_message_per_own_file(repo):
    repo.get_conversation = AsyncMock(return_value={
        "_id": "c1", "status": "active",
        "participants": [{"user_id": "u1"}, {"user_id": "u2"}],
    })
    with patch("app.modules.files.repository.get_file",
               new=AsyncMock(side_effect=lambda fid: {"_id": fid, "user_id": "u1"})):
        out = await comm_service.share_assets("c1", BUYER, ["a", "b"])
    assert len(out["messages"]) == 2
    assert repo.create_message.await_count == 2


# ── admins hear about new applications ────────────────────────────────────

def _admins(ids):
    cursor = MagicMock()
    cursor.to_list = AsyncMock(return_value=[{"_id": i, "role": "admin"} for i in ids])
    coll = MagicMock()
    coll.find = MagicMock(return_value=cursor)
    return coll


async def test_every_admin_is_notified_with_a_config_driven_summary():
    cfg = _agri({"producer": ["primary_crops", "country"]})
    notify = AsyncMock()
    with patch.object(profiles_service, "get_collection", return_value=_admins(["a1", "a2"])), \
         patch("app.modules.notifications.service.create_notification", new=notify):
        await profiles_service._notify_admins_of_application(
            {"_id": "app-1"}, "producer", PRODUCER_PROFILE["fields"], cfg
        )

    assert [c.kwargs["user_id"] for c in notify.await_args_list] == ["a1", "a2"]
    data = notify.await_args_list[0].kwargs["data"]
    assert notify.await_args_list[0].kwargs["notification_type"] == "application_submitted"
    assert data["application_id"] == "app-1"
    assert data["participant_type"] == "producer"
    assert "Barley" in data["summary"] and "Canada" in data["summary"]
    assert "secret" not in data["summary"]


async def test_admin_notification_failure_never_blocks_submission():
    with patch.object(profiles_service, "get_collection", side_effect=RuntimeError("db down")):
        await profiles_service._notify_admins_of_application({"_id": "app-1"}, "producer", {}, _agri())


# ── the one-off merge of conversations duplicated before one-per-pair ──────

def test_merge_plan_keeps_the_most_useful_conversation_per_pair():
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "scripts" / "merge_duplicate_conversations.py"
    spec = importlib.util.spec_from_file_location("merge_dupes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    a, b, c = {"user_id": "a"}, {"user_id": "b"}, {"user_id": "c"}
    convs = [
        {"id": "old-active", "participants": [a, b], "status": "active", "updated_at": "2026-01-01"},
        {"id": "new-closed", "participants": [b, a], "status": "closed", "updated_at": "2026-06-01"},
        {"id": "newer-active", "participants": [a, b], "status": "active", "updated_at": "2026-03-01"},
        {"id": "alone", "participants": [a, c], "status": "pending", "updated_at": "2026-02-01"},
    ]
    assert module.plan_merges(convs) == [("newer-active", ["old-active", "new-closed"])]
