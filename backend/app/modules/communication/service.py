"""Communication service: conversations and messages."""

from __future__ import annotations

from typing import Any

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.marketplace_config import MarketplaceConfig, get_marketplace_config
from app.engine.permission_engine import can_initiate_conversation, check_permission, has_completed_required_onboarding
from app.modules.communication import repository as repo


async def create_conversation(
    initiator: dict[str, Any],
    receiver_id: str,
    initial_message: str | None,
    config: MarketplaceConfig,
) -> dict[str, Any]:
    from app.modules.auth.repository import find_user_by_id

    receiver = await find_user_by_id(receiver_id)
    if not receiver:
        raise NotFoundError("Receiver not found")

    initiator_type = initiator.get("participant_type", "")
    receiver_type = receiver.get("participant_type", "")
    initiator_id = initiator["_id"]

    if not has_completed_required_onboarding(config, initiator):
        raise ForbiddenError("Complete onboarding before initiating conversations")
    if not has_completed_required_onboarding(config, receiver):
        raise ForbiddenError("Cannot start a conversation with a user who has not completed onboarding")

    allowed, requires_approval = can_initiate_conversation(config, initiator_type, receiver_type)
    if not allowed:
        raise ForbiddenError(
            f"{initiator_type} cannot initiate conversations with {receiver_type}"
        )
    # conversation_rules is the pairwise matrix (who may message whom); the permission
    # flags are the coarser, per-type kill switches -- both must hold. A rule naming a
    # pair does not override a type that has had conversations turned off entirely.
    if not check_permission(config, initiator_type, "can_initiate_conversation"):
        raise ForbiddenError(f"{initiator_type} cannot initiate conversations")
    if not check_permission(config, receiver_type, "can_receive_conversation"):
        raise ForbiddenError(f"{receiver_type} cannot receive conversations")

    rule_key = f"{initiator_type}->{receiver_type}"
    status = "pending" if requires_approval else "active"

    # One conversation per pair. An open, pending or declined one is returned as it is
    # (nothing new is created or sent, so a declined request can't be repeated); a closed
    # one is reopened as a fresh request carrying the new message.
    existing = await repo.find_latest_conversation_between(initiator_id, receiver_id)
    if existing and existing.get("status") != "closed":
        return await _with_people(_serialize(existing), config, initiator_id)
    if existing:
        conv = await repo.update_conversation(
            str(existing["_id"]), {"status": status, "initiator_id": initiator_id, "rule_key": rule_key}
        ) or existing
        if initial_message:
            await repo.create_message(conversation_id=str(conv["_id"]), sender_id=initiator_id,
                                      content=initial_message)
        from app.modules.notifications.service import create_notification
        await create_notification(
            user_id=receiver_id,
            notification_type="chat_request",
            data={"conversation_id": str(conv["_id"]), "initiator_id": initiator_id},
        )
        return await _with_people(_serialize(conv), config, initiator_id)

    participants = [
        {"user_id": initiator_id, "participant_type": initiator_type},
        {"user_id": receiver_id, "participant_type": receiver_type},
    ]

    conv = await repo.create_conversation(
        participants=participants,
        initiator_id=initiator_id,
        rule_key=rule_key,
        status=status,
    )

    # Kept for a pending request too: it is the introduction the receiver reads before
    # deciding whether to accept (any participant can read a pending conversation).
    if initial_message and status in ("active", "pending"):
        await repo.create_message(
            conversation_id=str(conv["_id"]),
            sender_id=initiator_id,
            content=initial_message,
        )

    from app.modules.notifications.service import create_notification
    await create_notification(
        user_id=receiver_id,
        notification_type="chat_request",
        data={"conversation_id": str(conv["_id"]), "initiator_id": initiator_id},
    )

    return await _with_people(_serialize(conv), config, initiator_id)


async def accept_conversation(conv_id: str, user: dict) -> dict[str, Any]:
    user_id = user["_id"]
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user_id)
    if conv["status"] != "pending":
        raise ConflictError(f"Conversation is already {conv['status']}")
    if conv["initiator_id"] == user_id:
        raise ForbiddenError("Initiator cannot accept their own request")

    updated = await repo.update_conversation_status_if_current(conv_id, "pending", "active")
    if not updated:
        raise ConflictError("Conversation is no longer pending")

    from app.modules.notifications.service import create_notification
    await create_notification(
        user_id=conv["initiator_id"],
        notification_type="chat_request_approved",
        data={"conversation_id": conv_id},
    )
    return _serialize(updated)


async def reject_conversation(conv_id: str, user: dict) -> dict[str, Any]:
    user_id = user["_id"]
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user_id)
    if conv["status"] != "pending":
        raise ConflictError(f"Conversation is already {conv['status']}")

    updated = await repo.update_conversation_status_if_current(conv_id, "pending", "rejected")
    if not updated:
        raise ConflictError("Conversation is no longer pending")

    from app.modules.notifications.service import create_notification
    await create_notification(
        user_id=conv["initiator_id"],
        notification_type="chat_request_declined",
        data={"conversation_id": conv_id},
    )
    return _serialize(updated)


async def close_conversation(conv_id: str, user: dict) -> dict[str, Any]:
    user_id = user["_id"]
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user_id)
    updated = await repo.update_conversation_status(conv_id, "closed")
    if updated is None:  # deleted between the read above and this write
        raise NotFoundError("Conversation not found")
    return _serialize(updated)


async def get_conversation(conv_id: str, user: dict) -> dict[str, Any]:
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user["_id"])
    return await _with_people(_serialize(conv), get_marketplace_config(), str(user["_id"]))


async def list_conversations(user: dict) -> list[dict]:
    convs = await repo.list_conversations_for_user(user["_id"])
    config = get_marketplace_config()
    return [await _with_people(_serialize(c), config, str(user["_id"])) for c in convs]


async def _with_people(conv: dict[str, Any], config: MarketplaceConfig, viewer_id: str = "") -> dict[str, Any]:
    """Attach to each participant what the viewer may read of them: their type's name, a
    short reference, the synthetic mark, and the summary fields
    (``communication.summary_fields``) that ``visible_fields`` lets this viewer read."""
    from app.engine.visibility_engine import Viewer, relations_to, visible_fields
    from app.modules.profiles.labels import short_ref, type_name
    from app.modules.profiles.repository import get_profile_by_user

    relations = await relations_to(
        Viewer(user_id=viewer_id or None),
        [str(p.get("user_id") or "") for p in conv.get("participants", [])],
        config,
    )
    people = []
    rows: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for part in conv.get("participants", []):
        part = dict(part)
        ptype = part.get("participant_type") or ""
        part["type_label"] = type_name(config, ptype)
        profile = await get_profile_by_user(part["user_id"])
        schema = config.profile_schemas.get(ptype)
        if profile and schema:
            part["profile_id"] = str(profile.get("_id") or profile.get("id"))
            part["ref"] = short_ref({**profile, "participant_type": ptype})
            part["is_synthetic"] = bool(profile.get("is_synthetic"))
            visible = visible_fields(
                config, {**profile, "participant_type": ptype},
                relations.get(str(part["user_id"]), "other"),
            )
            wanted = config.communication.summary_fields.get(ptype, [])
            part["public_fields"] = {k: visible[k] for k in wanted if k in visible}
            if config.media.get(ptype):
                from app.modules.files.media import avatar_id

                # Only when this viewer may open it under the avatar kind's rule.
                part["avatar_file_id"] = await avatar_id(config, str(part["user_id"]), ptype, viewer_id)
            rows.append(({"participant_type": ptype, "fields": visible}, profile, part))
        people.append(part)
    # One picture per person (files/picture.py), the same as on every other path.
    from app.modules.files.picture import attach_pictures

    await attach_pictures(config, Viewer(user_id=viewer_id or None), [(e, p) for e, p, _ in rows])
    for entry, _, part in rows:
        part["picture"] = entry["picture"]
    conv["participants"] = people
    return conv


async def send_message(
    conv_id: str,
    user: dict,
    content: str,
    content_type: str = "text",
) -> dict[str, Any]:
    sender_id = user["_id"]
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, sender_id)
    if conv["status"] != "active":
        raise ForbiddenError("Conversation is not active")

    msg = await repo.create_message(conv_id, sender_id, content, content_type)

    from app.modules.notifications.service import create_notification
    for p in conv["participants"]:
        if p["user_id"] != sender_id:
            await create_notification(
                user_id=p["user_id"],
                notification_type="new_message",
                data={"conversation_id": conv_id, "sender_id": sender_id},
            )

    return _serialize(msg)


async def edit_message(conv_id: str, msg_id: str, user: dict, content: str) -> dict[str, Any]:
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user["_id"])

    msg = await repo.get_message(msg_id)
    if not msg or msg.get("conversation_id") != conv_id:
        raise NotFoundError("Message not found")
    if msg["sender_id"] != user["_id"]:
        raise ForbiddenError("Can only edit own messages")
    updated = await repo.update_message_for_sender_in_conversation(
        msg_id,
        conv_id,
        user["_id"],
        content,
    )
    if not updated:
        raise NotFoundError("Message not found")
    return _serialize(updated)


async def delete_message(conv_id: str, msg_id: str, user: dict) -> None:
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user["_id"])

    msg = await repo.get_message(msg_id)
    if not msg or msg.get("conversation_id") != conv_id:
        raise NotFoundError("Message not found")
    if msg["sender_id"] != user["_id"]:
        raise ForbiddenError("Can only delete own messages")
    deleted = await repo.delete_message_for_sender_in_conversation(msg_id, conv_id, user["_id"])
    if not deleted:
        raise NotFoundError("Message not found")


async def list_messages(conv_id: str, user: dict, skip: int = 0, limit: int = 50) -> list[dict]:
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, user["_id"])
    msgs = await repo.list_messages(conv_id, skip, limit)
    return [_serialize(m) for m in msgs]


async def share_assets(conv_id: str, user: dict, asset_ids: list[str]) -> dict[str, Any]:
    """Share the sender's own files into this conversation, one file message each.

    Every id must be a file the sender uploaded; otherwise one could post someone else's
    file as their own. All ids are checked before anything is posted."""
    from app.modules.files import repository as files_repo

    sender_id = user["_id"]
    conv = await _get_conversation_or_404(conv_id)
    _assert_participant(conv, sender_id)
    if conv["status"] != "active":
        raise ForbiddenError("Conversation is not active")

    for asset_id in asset_ids:
        doc = await files_repo.get_file(asset_id)
        if not doc or str(doc.get("user_id")) != str(sender_id):
            raise ForbiddenError("You can only share your own files")

    messages = []
    for asset_id in asset_ids:
        msg = await repo.create_message(
            conversation_id=conv_id,
            sender_id=sender_id,
            content=asset_id,
            content_type="file",
        )
        messages.append(_serialize(msg))
    return {"detail": f"Shared {len(messages)} file(s)", "messages": messages}


async def _get_conversation_or_404(conv_id: str) -> dict:
    conv = await repo.get_conversation(conv_id)
    if not conv:
        raise NotFoundError("Conversation not found")
    return conv


def _assert_participant(conv: dict, user_id: str) -> None:
    participant_ids = [p["user_id"] for p in conv["participants"]]
    if user_id not in participant_ids:
        raise ForbiddenError("Not a participant in this conversation")


def _serialize(doc: dict) -> dict:
    if doc is None:
        return {}
    doc = dict(doc)
    if "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    return doc
