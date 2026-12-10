from __future__ import annotations

from typing import Any

from app.core.exceptions import NotFoundError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.admin import repository as repo
from app.modules.ai import service as ai_service
from app.modules.profiles import repository as profiles_repo
from app.modules.profiles import service as profiles_service


# ── Dashboard ────────────────────────────────────────────────────────────

async def get_dashboard(config: MarketplaceConfig) -> dict[str, Any]:
    stats = await repo.get_dashboard_stats()
    stats["marketplace"] = {
        "name": config.marketplace.name,
        "industry": config.marketplace.industry,
        "participant_types": config.type_slugs(),
    }
    return stats


# ── User Listing ─────────────────────────────────────────────────────────

async def list_users(skip: int = 0, limit: int = 50) -> list[dict]:
    users = await repo.list_users(skip, limit)
    return [_serialize(u) for u in users]


async def search_users(
    *,
    q: str = "",
    role: str | None = None,
    participant_type: str | None = None,
    status: str | None = None,
    synthetic: bool | None = None,
    skip: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Filtered, paginated user list for the admin console, each user with a summary of
    their profile (id, status, type, synthetic, built-with-help). ``q`` matches part of the
    email; the other filters are exact. ``total`` counts every match, not just this page."""
    from app.core.database import get_collection

    users = await repo.find_users({"participant_type": participant_type} if participant_type else {})
    synthetic_owners: set[str] | None = None
    if synthetic is not None:
        rows = await get_collection("profiles").find({"is_synthetic": True}, {"user_id": 1}).to_list(length=None)
        synthetic_owners = {str(r.get("user_id")) for r in rows}

    needle = q.strip().lower()
    matched = []
    for u in users:
        if needle and needle not in str(u.get("email", "")).lower():
            continue
        if role and u.get("role", "user") != role:
            continue
        active = u.get("is_active") is not False
        if (status == "active" and not active) or (status == "deactivated" and active):
            continue
        if synthetic_owners is not None and (str(u["_id"]) in synthetic_owners) != synthetic:
            continue
        matched.append(u)

    page = []
    for u in matched[skip:skip + limit]:
        profile = await profiles_repo.get_profile_by_user(str(u["_id"]))
        item = _serialize(u)
        item["profile"] = {
            "id": str(profile["_id"]),
            "status": profile.get("status"),
            "participant_type": profile.get("participant_type"),
            "is_synthetic": bool(profile.get("is_synthetic")),
            "assisted": bool(profile.get("assisted_by")),
        } if profile else None
        page.append(item)
    return {"users": page, "total": len(matched), "skip": skip, "limit": limit}


# ── Applications ─────────────────────────────────────────────────────────

async def list_applications(status: str | None = None) -> list[dict]:
    apps = await profiles_repo.list_applications(status)
    return [_serialize(a) for a in apps]


async def approve_application(app_id: str) -> dict[str, Any]:
    return await profiles_service.approve_application(app_id)


async def reject_application(
    app_id: str, feedback: str | None = None
) -> dict[str, Any]:
    return await profiles_service.reject_application(app_id, feedback or "")


# ── Config Summary ───────────────────────────────────────────────────────

async def get_config_summary(config: MarketplaceConfig) -> dict[str, Any]:
    return {
        "marketplace": config.marketplace.model_dump(),
        "participant_types": [pt.model_dump() for pt in config.participant_types],
        "communication_rules": [r.model_dump() for r in config.communication.conversation_rules],
        "discovery": config.discovery.model_dump(),
    }


# ── User Management ─────────────────────────────────────────────────────

async def get_user(user_id: str) -> dict:
    user = await repo.get_user(user_id)
    if not user:
        raise NotFoundError("User not found")
    return _serialize(user)


async def update_user_role(user_id: str, role: str) -> dict:
    user = await repo.update_user_role(user_id, role)
    if not user:
        raise NotFoundError("User not found")
    return _serialize(user)


async def deactivate_user(user_id: str) -> dict:
    user = await repo.deactivate_user(user_id)
    if not user:
        raise NotFoundError("User not found")
    return _serialize(user)


async def activate_user(user_id: str) -> dict:
    user = await repo.activate_user(user_id)
    if not user:
        raise NotFoundError("User not found")
    return _serialize(user)


# ── Profile Override ─────────────────────────────────────────────────────

async def get_profile_full(profile_id: str) -> dict:
    profile = await profiles_repo.get_profile_by_id(profile_id)
    if not profile:
        raise NotFoundError("Profile not found")
    return _serialize(profile)


async def update_profile_status(profile_id: str, status: str) -> dict:
    profile = await profiles_repo.update_profile(profile_id, {"status": status})
    if not profile:
        raise NotFoundError("Profile not found")
    return _serialize(profile)


# ── Conversation Oversight ───────────────────────────────────────────────

async def list_all_conversations(
    skip: int = 0, limit: int = 50, status: str | None = None
) -> list[dict]:
    convos = await repo.list_all_conversations(skip, limit, status)
    return [_serialize(c) for c in convos]


async def get_conversation_messages(
    conversation_id: str, skip: int = 0, limit: int = 50
) -> list[dict]:
    msgs = await repo.get_conversation_messages(conversation_id, skip, limit)
    return [_serialize(m) for m in msgs]


# ── AI / LLM (delegates to ai_service) ──────────────────────────────────

async def get_llm_settings() -> dict:
    return await ai_service.get_llm_settings()


async def update_llm_settings(updates: dict) -> dict:
    return await ai_service.update_llm_settings(updates)


async def get_models(provider: str | None = None) -> list[dict]:
    return await ai_service.get_models(provider)


async def get_providers() -> list[dict]:
    return await ai_service.get_providers()


async def validate_provider(provider_id: str) -> dict:
    return await ai_service.validate_provider(provider_id)


async def list_prompts() -> list[dict]:
    return await ai_service.list_prompts()


async def update_prompt(intent: str, template: str) -> dict:
    return await ai_service.update_prompt(intent, template)


async def list_documents(skip: int = 0, limit: int = 50) -> list[dict]:
    return await ai_service.list_documents(skip, limit)


async def delete_document(doc_id: str) -> None:
    return await ai_service.delete_document(doc_id)


# ── FAQ ──────────────────────────────────────────────────────────────────

async def create_faq(data: dict) -> dict:
    faq = await repo.create_faq(data)
    return _serialize(faq)


async def get_faq(faq_id: str) -> dict:
    faq = await repo.get_faq(faq_id)
    if not faq:
        raise NotFoundError("FAQ not found")
    return _serialize(faq)


async def update_faq(faq_id: str, updates: dict) -> dict:
    faq = await repo.update_faq(faq_id, updates)
    if not faq:
        raise NotFoundError("FAQ not found")
    return _serialize(faq)


async def delete_faq(faq_id: str) -> dict:
    found = await repo.get_faq(faq_id)
    if not found:
        raise NotFoundError("FAQ not found")
    await repo.delete_faq(faq_id)
    return {"deleted": True}


async def list_faqs(active_only: bool = False) -> list[dict]:
    faqs = await repo.list_faqs(active_only)
    return [_serialize(f) for f in faqs]


# ── Helpers ──────────────────────────────────────────────────────────────

def _serialize(doc: dict) -> dict:
    if doc is None:
        return {}
    doc = dict(doc)
    if "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    return doc
