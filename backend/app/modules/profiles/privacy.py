"""Participants' own hiding controls, for any marketplace (``privacy`` in marketplace.yaml).

Some participants can't be seen to be looking: someone employed exploring a move, a supplier
whose usual buyer is also in the market. A ``privacy.hiding`` rule lets participants of one type:

  - hide from browse and search entirely (``hidden_from_browse``, when the rule's ``browse``
    is true): nobody finds them by browsing or searching, though matching can still propose
    them privately; and
  - hide from named profiles of the rule's ``from_types`` (``hidden_from``): those see nothing
    at all, not in matches, browse, search, the profile page or its media.

A ``privacy.interest`` rule lets a sender tell a receiver profile they are interested, without
writing first and without being named.

Stored on the profile record under ``privacy``, never as a profile field, so it can't reach
matching scores, discovery filters or an AI summary. Admins are never hidden from.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.core.marketplace_config import HidingRule, MarketplaceConfig


def of(profile: dict | None) -> dict[str, Any]:
    p = (profile or {}).get("privacy") or {}
    return {"hidden_from_browse": bool(p.get("hidden_from_browse")),
            "hidden_from": [str(x) for x in (p.get("hidden_from") or [])]}


def rule_for(config: MarketplaceConfig, participant_type: str | None) -> HidingRule | None:
    return next((r for r in config.privacy.hiding if r.who == participant_type), None)


def hides_from(profile: dict | None, viewer_profile_id: str | None) -> bool:
    """True when this profile's owner has hidden from the viewer's profile by name."""
    return bool(viewer_profile_id) and str(viewer_profile_id) in of(profile)["hidden_from"]


async def viewer_profile_id(viewer: dict | None) -> str | None:
    from app.modules.profiles import repository as repo

    if not viewer or viewer.get("role") == "admin":
        return None
    prof = await repo.get_profile_by_user(str(viewer.get("_id")))
    return str(prof["_id"]) if prof else None


async def hidden_profile_ids(viewer: dict | None, *, browsing: bool) -> set[str]:
    """Profile ids this viewer must not see. ``browsing`` adds everyone hidden from browse."""
    from sqlalchemy import text

    from app.core.database import session_scope

    if viewer and viewer.get("role") == "admin":
        return set()
    vid = await viewer_profile_id(viewer)
    sql = "SELECT id FROM profiles WHERE (data->'privacy'->'hidden_from') ? :vid"
    if browsing:
        sql += " OR (data->'privacy'->>'hidden_from_browse') = 'true'"
    async with session_scope() as session:
        rows = (await session.execute(text(sql), {"vid": vid or ""})).all()
    return {str(r[0]) for r in rows}


async def guard_view(profile: dict | None, viewer: dict | None) -> None:
    """A profile hidden from this viewer by name reads as not found, exactly like a missing one."""
    if profile and (profile.get("privacy") or {}).get("hidden_from") \
            and hides_from(profile, await viewer_profile_id(viewer)):
        raise NotFoundError("Profile not found")


async def describe(config: MarketplaceConfig, settings: dict[str, Any]) -> dict[str, Any]:
    """The settings with a short, non-identifying label for each profile hidden from."""
    from app.modules.profiles import repository as repo
    from app.modules.profiles.labels import party_label

    out = []
    for pid in settings["hidden_from"]:
        prof = await repo.get_profile_by_id(pid)
        out.append({"profile_id": pid, "label": party_label(config, prof) if prof else "A profile"})
    return {**settings, "hidden_profiles": out}


async def update(config: MarketplaceConfig, user: dict, *, hidden_from_browse: bool | None = None,
                 hide: str | None = None, unhide: str | None = None) -> dict[str, Any]:
    """Change the caller's own settings, within their type's hiding rule."""
    from app.modules.profiles import repository as repo

    rule = rule_for(config, user.get("participant_type"))
    if rule is None:
        raise ForbiddenError("Your profile type can't hide")
    me = await repo.get_profile_by_user(str(user["_id"]))
    if not me:
        raise NotFoundError("No profile yet")
    s = of(me)
    if hidden_from_browse is not None:
        if hidden_from_browse and not rule.browse:
            raise ForbiddenError("Your profile type can't hide from browse and search")
        s["hidden_from_browse"] = bool(hidden_from_browse)
    if hide:
        target = await repo.get_profile_by_id(hide)
        if not target or target.get("participant_type") not in rule.from_types:
            raise AppError("You can't hide from that profile", status_code=422)
        if hide not in s["hidden_from"]:
            s["hidden_from"].append(hide)
    if unhide:
        s["hidden_from"] = [x for x in s["hidden_from"] if x != unhide]
    await repo.update_profile(str(me["_id"]), {"privacy": s})
    return await describe(config, s)


def may_signal(config: MarketplaceConfig, sender_type: str | None, receiver_type: str | None) -> bool:
    return any(r.sender == sender_type and r.receiver == receiver_type for r in config.privacy.interest)


async def signal_interest(config: MarketplaceConfig, user: dict, profile_id: str) -> dict[str, Any]:
    """Tell a profile's owner the caller is interested, without writing first and without being
    named: the receiver gets a notification pointing at the match report from their side, and
    nothing identifies the sender beyond what matching already shows. Once per receiver."""
    from app.modules.notifications.service import create_notification
    from app.modules.profiles import repository as repo

    me = await repo.get_profile_by_user(str(user["_id"]))
    target = await repo.get_profile_by_id(profile_id)
    if not me or not target or not may_signal(config, me.get("participant_type"), target.get("participant_type")):
        raise NotFoundError("Profile not found")
    if profile_id in of(me)["hidden_from"]:
        raise AppError("You've hidden your profile from this one; unhide it first.", status_code=409)
    sent = [str(x) for x in (me.get("interest_sent") or [])]
    if profile_id in sent:
        return {"sent": False, "already": True}
    await create_notification(user_id=str(target["user_id"]), notification_type="interest_signalled",
                              data={"candidate_id": str(me["_id"]),
                                    "candidate_type": me.get("participant_type")})
    await repo.update_profile(str(me["_id"]), {"interest_sent": sent + [profile_id]})
    return {"sent": True, "already": False}


def interest_sent(profile: dict | None, profile_id: str) -> bool:
    return profile_id in [str(x) for x in ((profile or {}).get("interest_sent") or [])]
