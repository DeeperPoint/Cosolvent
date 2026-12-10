"""Profile pictures, photo galleries and documents, for any marketplace (``media`` in
marketplace.yaml: per participant type, the kinds its profiles can carry).

Stored as ordinary uploads (the ``files`` collection) with the kind's name as the category,
never as profile fields, so a file id can't leak into discovery, search, matching or an AI
summary. Who may open each kind is its ``shown`` rule:

  any           any logged-in user who may see the profile (stored public)
  after_opt_in  the two have an accepted conversation or share a deal (stored private)
  after_reveal  they share a deal that has moved past its first, anonymous disclosure stage
                (stored private). Right for a face: a photo before contact would undo the
                deal's anonymous first stage.

The owner and admins always see their own. Uploads are checked by their first bytes, not by the
type the browser claims; SVG is refused (it can carry script). The rule here is authoritative over
the privacy stored on the file, so a file uploaded under an older rule follows the current one.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError, ForbiddenError
from app.core.marketplace_config import MarketplaceConfig, MediaKind

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
DOC_TYPES = IMAGE_TYPES | {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
SNIFF_BYTES = 16


def kind_of(config: MarketplaceConfig, category: str | None) -> tuple[str, MediaKind] | None:
    """(owning participant type, kind) for a media category; None for any other upload."""
    for owner_type, kinds in config.media.items():
        for kind in kinds:
            if kind.name == category:
                return owner_type, kind
    return None


def sniff(head: bytes) -> str | None:
    """The real type from the file's first bytes (None if it isn't one we accept)."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "application/msword"
    if head.startswith(b"PK\x03\x04"):
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return None


def stored_privacy(kind: MediaKind) -> str:
    return "public" if kind.shown == "any" else "private"


def check_upload(config: MarketplaceConfig, category: str, user: dict, head: bytes, existing: int) -> tuple[str, str]:
    """Validate a media upload; returns (privacy, content_type) to store. Raises on anything else."""
    found = kind_of(config, category)
    if found is None:
        raise AppError(f"Unknown media kind '{category}'", status_code=422)
    owner_type, kind = found
    if user.get("role") != "admin" and user.get("participant_type") != owner_type:
        from app.modules.profiles.labels import type_name

        raise ForbiddenError(f"Only a {type_name(config, owner_type)} can add {kind.label or kind.name.replace('_', ' ')}")
    real = sniff(head)
    allowed = IMAGE_TYPES if kind.kind == "image" else DOC_TYPES
    if real not in allowed:
        want = "a JPEG, PNG or WebP image" if kind.kind == "image" else "a PDF, Word document or image"
        raise AppError(f"That file isn't {want}.", status_code=422)
    if kind.max > 1 and existing >= kind.max:
        raise AppError(f"You can add up to {kind.max}; delete one first.", status_code=422)
    return stored_privacy(kind), real


async def connected(user_a: str, user_b: str) -> bool:
    """True when the two have opted in to each other: an accepted conversation, or a shared deal."""
    from app.modules.communication import repository as comm_repo
    from app.modules.deals import repository as deals_repo
    from app.modules.deals import story

    if not user_a or not user_b or user_a == user_b:
        return False
    conv = await comm_repo.find_latest_conversation_between(user_a, user_b)
    if conv and conv.get("status") == "active":
        return True
    return any(story.is_party(d, user_b) for d in await deals_repo.list_deals_for_user(user_a))


async def revealed(config: MarketplaceConfig, user_a: str, user_b: str) -> bool:
    """True when the two share a deal past its first (anonymous) disclosure stage."""
    from app.modules.deals import repository as deals_repo
    from app.modules.deals import story

    if not user_a or not user_b or user_a == user_b:
        return False
    first = config.story_progression.disclosure_levels[0]
    return any(
        story.is_party(d, user_b) and d.get("disclosure_level") not in (None, "", first)
        for d in await deals_repo.list_deals_for_user(user_a)
    )


async def _may_see(config: MarketplaceConfig, kind: MediaKind, owner_id: str, viewer_id: str) -> bool:
    if kind.shown == "any":
        return True
    if kind.shown == "after_reveal":
        return await revealed(config, owner_id, viewer_id)
    return await connected(owner_id, viewer_id)


async def can_open(config: MarketplaceConfig, file_doc: dict, viewer: dict) -> bool:
    """Read access to a media file by its kind's rule (owner and admins always)."""
    found = kind_of(config, file_doc.get("category"))
    if found is None:
        return False
    owner_id, viewer_id = str(file_doc.get("user_id") or ""), str(viewer.get("_id") or "")
    if viewer.get("role") == "admin" or owner_id == viewer_id:
        return True
    return await _may_see(config, found[1], owner_id, viewer_id)


def _item(doc: dict, kind: MediaKind) -> dict:
    return {
        "id": str(doc["_id"]),
        "kind": kind.name,
        "label": kind.label,
        "filename": doc.get("filename"),
        "content_type": doc.get("content_type"),
        "size_bytes": doc.get("size_bytes"),
        "created_at": str(doc.get("created_at", "")),
    }


async def media_for_owner(config: MarketplaceConfig, owner_id: str, owner_type: str, viewer: dict) -> dict:
    """What ``viewer`` may see of ``owner_id``'s photos and files, grouped for display. The
    caller has already checked the viewer may see the profile itself. Open a file with
    ``GET /api/files/{id}``, which applies the same rule."""
    from app.modules.files import repository as repo

    viewer_id = str(viewer.get("_id") or "")
    sees_all = viewer_id == owner_id or viewer.get("role") == "admin"
    kinds = {k.name: k for k in config.media.get(owner_type, [])}
    decided: dict[str, bool] = {}

    async def may(kind: MediaKind) -> bool:
        if sees_all:
            return True
        if kind.shown not in decided:
            decided[kind.shown] = await _may_see(config, kind, owner_id, viewer_id)
        return decided[kind.shown]

    docs = sorted((d for d in await repo.list_files_for_user(owner_id) if d.get("category") in kinds),
                  key=lambda d: str(d.get("created_at", "")))
    out: dict[str, Any] = {"owner_type": owner_type, "avatar": None, "gallery": [], "documents": [], "locked": []}
    for d in docs:
        kind = kinds[d["category"]]
        if not await may(kind):
            continue
        if kind.role == "avatar":
            out["avatar"] = _item(d, kind)
        elif kind.role == "gallery":
            out["gallery"].append(_item(d, kind))
        else:
            out["documents"].append(_item(d, kind))
    # Say which kinds are held back by their rule, not by whether a file exists, so an empty
    # card never tells a stranger whether there is anything behind it.
    if not sees_all:
        out["locked"] = [{"kind": k.name, "shown": k.shown} for k in kinds.values() if not await may(k)]
    return out


async def avatar_id(config: MarketplaceConfig, owner_id: str, owner_type: str, viewer_id: str) -> str | None:
    """The owner's current picture id if the viewer may open it (for avatars in lists)."""
    from app.modules.files import repository as repo

    kind = next((k for k in config.media.get(owner_type, []) if k.role == "avatar"), None)
    if kind is None:
        return None
    docs = [d for d in await repo.list_files_for_user(owner_id) if d.get("category") == kind.name]
    if not docs:
        return None
    if viewer_id != owner_id and not await _may_see(config, kind, owner_id, viewer_id):
        return None
    return str(docs[-1]["_id"])
