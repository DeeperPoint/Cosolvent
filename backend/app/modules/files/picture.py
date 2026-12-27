"""The one picture shown beside a participant, the same on every path that shows one (D2).

A participant can have two kinds of picture:

* an **upload** of the type's avatar media kind (``media`` in marketplace.yaml, role
  ``avatar``). Who may open it is the kind's ``shown`` rule (files/media.py), so a real photo
  or logo can wait until the two have opted in;
* the **``profile_image`` field**: a public profile field. The engine gives every profile
  schema one (core/marketplace_config.py), so an import never drops it. Synthetic twins fill it
  with a generated identity mark (MarketForge-internal ``population-imagery``).

``picture`` is what a front end draws. The upload wins when this viewer may open it; otherwise
the field, when the viewer may read it; otherwise ``source: "none"``, and the front end draws
its placeholder. ``generated`` is true for a synthetic participant, and ``label`` is then the
words to show beside the image, so every front end says the same thing.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from app.core.marketplace_config import IMAGE_FIELD, MarketplaceConfig, MediaKind
from app.engine.visibility_engine import Viewer

MARK_LABEL = "Generated identity mark · not a photograph"
SYNTHETIC_UPLOAD_LABEL = "Generated image · synthetic participant"


class Picture(TypedDict):
    source: Literal["upload", "field", "none"]
    #: the upload, opened with ``GET /api/files/{file_id}/download`` (source ``upload``)
    file_id: str | None
    #: the ``profile_image`` value, a path the front end serves (source ``field``)
    url: str | None
    generated: bool
    label: str | None


def _picture(source: Literal["upload", "field", "none"], synthetic: bool, *,
             file_id: str | None = None, url: str | None = None) -> Picture:
    label = None
    if synthetic and source == "field":
        label = MARK_LABEL
    elif synthetic and source == "upload":
        label = SYNTHETIC_UPLOAD_LABEL
    return {"source": source, "file_id": file_id, "url": url,
            "generated": synthetic and source != "none", "label": label}


def no_picture() -> Picture:
    """Nothing to show: the front end draws its placeholder."""
    return _picture("none", False)


def avatar_kind(config: MarketplaceConfig, owner_type: str) -> MediaKind | None:
    return next((k for k in config.media.get(owner_type, []) if k.role == "avatar"), None)


class _Standing:
    """Who the viewer has opted in with, read once however many owners are on the list
    (the same two tests as files/media.py ``connected`` and ``revealed``)."""

    def __init__(self, config: MarketplaceConfig, viewer_id: str):
        self.config, self.viewer_id = config, viewer_id
        self._connected: set[str] | None = None
        self._revealed: set[str] | None = None

    async def _load(self) -> None:
        from app.modules.communication import repository as comm_repo
        from app.modules.deals import repository as deals_repo

        first = self.config.story_progression.disclosure_levels[0]
        connected: set[str] = set()
        revealed: set[str] = set()
        for deal in await deals_repo.list_deals_for_user(self.viewer_id):
            ids = {str(p.get("user_id")) for p in deal.get("parties", []) if p.get("user_id")}
            connected |= ids
            if deal.get("disclosure_level") not in (None, "", first):
                revealed |= ids
        seen: set[str] = set()
        # Newest first: only the pair's latest conversation counts, as in media.connected.
        for conv in await comm_repo.list_conversations_for_user(self.viewer_id):
            for p in conv.get("participants", []):
                other = str(p.get("user_id") or "")
                if not other or other == self.viewer_id or other in seen:
                    continue
                seen.add(other)
                if conv.get("status") == "active":
                    connected.add(other)
        self._connected, self._revealed = connected, revealed

    async def may_see(self, kind: MediaKind, owner_id: str) -> bool:
        if kind.shown == "any":
            return True
        if self._connected is None:
            await self._load()
        assert self._connected is not None and self._revealed is not None
        return owner_id in (self._revealed if kind.shown == "after_reveal" else self._connected)


class _DealStanding:
    """Within one deal every party has opted in to the others, and past the deal's first stage
    they are revealed to each other, whichever party is reading."""

    def __init__(self, revealed: bool):
        self.revealed = revealed

    async def may_see(self, kind: MediaKind, owner_id: str) -> bool:
        return kind.shown != "after_reveal" or self.revealed


async def pictures_for(
    config: MarketplaceConfig, viewer: Viewer, owners: list[dict[str, Any]],
    *, deal_revealed: bool | None = None,
) -> dict[str, Picture]:
    """Each owner's picture as ``viewer`` may see it, keyed by user id.

    ``owners``: stored profiles, each with ``user_id``, ``participant_type``, ``is_synthetic``
    and ``fields`` already passed through ``visible_fields`` for this viewer, so a field the
    viewer can't read gives no picture. Files are read once for the whole list.

    ``deal_revealed``: the owners are the parties of one deal, shown alike to each of them; the
    value says whether the deal is past its first stage (files/media.py ``revealed``)."""
    kinds = {o["participant_type"]: avatar_kind(config, o["participant_type"]) for o in owners}
    type_of = {str(o.get("user_id") or ""): o["participant_type"] for o in owners}
    ids = [uid for uid, t in type_of.items() if uid and kinds.get(t)]
    latest: dict[str, str] = {}
    # A signed-out viewer opens no upload (media ``any`` means any signed-in user).
    if viewer.user_id or viewer.is_admin or deal_revealed is not None:
        from app.modules.files import repository as files_repo

        names = sorted({k.name for k in kinds.values() if k})
        for doc in await files_repo.list_files_in_categories(ids, names):
            kind = kinds.get(type_of.get(str(doc.get("user_id")), ""))
            if kind and doc.get("category") == kind.name:
                latest[str(doc["user_id"])] = str(doc["_id"])  # oldest first, so the last wins

    standing: _Standing | _DealStanding = (
        _DealStanding(deal_revealed) if deal_revealed is not None else _Standing(config, viewer.user_id or "")
    )
    out: dict[str, Picture] = {}
    for o in owners:
        uid = str(o.get("user_id") or "")
        synthetic = bool(o.get("is_synthetic"))
        kind = kinds.get(o["participant_type"])
        if kind and uid in latest and (
            viewer.is_admin or uid == viewer.user_id or await standing.may_see(kind, uid)
        ):
            out[uid] = _picture("upload", synthetic, file_id=latest[uid])
            continue
        mark = (o.get("fields") or {}).get(IMAGE_FIELD)
        if isinstance(mark, str) and mark.strip():
            out[uid] = _picture("field", synthetic, url=mark)
        else:
            out[uid] = _picture("none", synthetic)
    return out


async def attach_pictures(
    config: MarketplaceConfig, viewer: Viewer, rows: list[tuple[dict[str, Any], dict[str, Any]]],
    *, deal_revealed: bool | None = None,
) -> None:
    """Set ``picture`` on each response entry. ``rows``: (entry, stored profile) pairs, where
    the entry's ``fields`` are what this viewer may read."""
    owners = [
        {"user_id": str(doc.get("user_id") or ""), "participant_type": entry["participant_type"],
         "is_synthetic": doc.get("is_synthetic"), "fields": entry.get("fields") or {}}
        for entry, doc in rows
    ]
    pics = await pictures_for(config, viewer, owners, deal_revealed=deal_revealed)
    for (entry, _), owner in zip(rows, owners, strict=True):
        entry["picture"] = pics.get(owner["user_id"]) or _picture("none", bool(owner["is_synthetic"]))
