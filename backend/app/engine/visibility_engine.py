"""What one person may read of another participant's profile: the one place that decides it.

Every path that returns, stores or quotes another participant's fields passes them through
``visible_fields`` (search, browse, suggested matches, match stories, conversation summaries,
the profile view, deal party labels, facilitator candidates). The matching engine itself reads
the stored record and never shows it to a person.

What each relation sees (the owner's ruling of 2026-12-20):

==========================  ==========================================================
``owner`` / ``admin``       every field
``other``                   ``public`` fields only. This is every other person, signed in
                            or not, including a counterparty whose deal has not reached
                            double opt-in
``counterparty_revealed``   ``public`` fields, plus fields marked ``reveal: contact``,
                            plus the ``protected`` fields the owner chose to share
                            (``sharing.on_opt_in`` on the profile)
==========================  ==========================================================

A ``private`` field is never shown to another person. A field missing from the schema, or a
type with no schema, shows nothing.

Built to take more reveal levels later (a field's ``reveal`` names a level, and the owner's
choices are kept per level), but only the two above exist now.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from app.core.marketplace_config import MarketplaceConfig, ProfileSchema

#: What a person is to the owner of the profile being read.
Relation = Literal["owner", "admin", "other", "counterparty_revealed"]

#: Who is asking, for access checks (search permissions, anonymous filtering). It does not
#: decide which fields are shown: ``visible_fields`` does.
ViewerTier = Literal["anonymous", "authenticated", "owner"]

#: The key on a stored profile that holds the owner's sharing choices.
SHARING_KEY = "sharing"
#: The reveal level whose sharing choices exist now: double opt-in.
ON_OPT_IN = "on_opt_in"


@dataclass(frozen=True)
class Viewer:
    """The person reading. ``user_id`` is None when signed out."""

    user_id: str | None = None
    is_admin: bool = False

    @classmethod
    def of(cls, user: dict[str, Any] | None) -> Viewer:
        if not user:
            return cls()
        uid = user.get("_id") or user.get("id")
        return cls(user_id=str(uid) if uid else None, is_admin=user.get("role") == "admin")


def shareable_fields(schema: ProfileSchema) -> set[str]:
    """The fields an owner may choose to share at opt-in: the ``protected`` ones."""
    return {f.name for f in schema.all_fields if f.visibility == "protected"}


def shared_on_opt_in(profile: dict[str, Any], schema: ProfileSchema) -> set[str]:
    """The fields this owner chose to share at opt-in, limited to ones that may be shared."""
    chosen = ((profile.get(SHARING_KEY) or {}).get(ON_OPT_IN)) or []
    return set(chosen) & shareable_fields(schema)


def visible_fields(config: MarketplaceConfig, profile: dict[str, Any], relation: Relation) -> dict[str, Any]:
    """The fields of ``profile`` (a stored profile: ``participant_type``, ``fields`` and,
    optionally, ``sharing``) that a person with ``relation`` to its owner may read."""
    fields = profile.get("fields") or {}
    if relation in ("owner", "admin"):
        return dict(fields)
    schema = config.profile_schemas.get(str(profile.get("participant_type") or ""))
    if schema is None:
        return {}
    shown = {f.name for f in schema.all_fields if f.visibility == "public"}
    if relation == "counterparty_revealed":
        shown |= {f.name for f in schema.all_fields if f.reveal == "contact" and f.visibility != "private"}
        shown |= shared_on_opt_in(profile, schema)
    return {k: v for k, v in fields.items() if k in shown}


def public_field_names(schema: ProfileSchema) -> set[str]:
    """Fields anyone may read; the only ones a search by another person may condition on."""
    return {f.name for f in schema.all_fields if f.visibility == "public"}


async def relations_to(
    viewer: Viewer, owner_ids: Iterable[str], config: MarketplaceConfig
) -> dict[str, Relation]:
    """``viewer``'s relation to each owner. Reads the viewer's deals once, however many owners.

    Two people are revealed to each other when they are both active parties of a deal at the
    market's final disclosure level: every principal consented to each advance, so that is
    double opt-in. A deal short of it, or one either of them has left, reveals nothing."""
    owners = [str(o) for o in owner_ids if o]
    if viewer.is_admin:
        return dict.fromkeys(owners, "admin")
    out: dict[str, Relation] = dict.fromkeys(owners, "other")
    if not viewer.user_id:
        return out
    for o in owners:
        if o == viewer.user_id:
            out[o] = "owner"
    others = {o for o in owners if o != viewer.user_id}
    if not others:
        return out

    from app.modules.deals import repository as deals_repo
    from app.modules.deals import story

    final = config.story_progression.disclosure_levels[-1]
    for deal in await deals_repo.list_deals_for_user(viewer.user_id):
        if deal.get("disclosure_level") != final:
            continue
        active = set(story.active_party_ids(deal))
        if viewer.user_id not in active:
            continue
        for o in others & active:
            out[o] = "counterparty_revealed"
    return out


async def relation_to(viewer: Viewer, owner_id: str, config: MarketplaceConfig) -> Relation:
    """``relations_to`` for one owner."""
    return (await relations_to(viewer, [owner_id], config)).get(str(owner_id), "other")
