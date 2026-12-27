"""Deals service — the confidential deal-assembly intermediary (GAP-4/5/6/15).

The deal is a **witnessed story-version chain**, not a mutable CRUD record. A match yields
an anonymous Stage-1 story version; parties respond with acknowledge / annotate / correct;
a version every required party has acknowledged (uncorrected, within the window) becomes a
**milestone**. Milestones accumulate detail until one validates as template-complete for the
chosen deal instrument and is acknowledged under the final wording — that milestone **is** the
Deal Brief. Two primitives only: ACKNOWLEDGE (epistemic) and CONSENT (authorization).

Design source: MarketForge `framework/story-progression-system.md`.
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from app.core.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.deals import composer, repository as repo, story
from app.modules.deals.hashing import content_hash
from app.modules.deals.templates import validate_snapshot

logger = logging.getLogger("cosolvent.deals.service")

TERMINAL_DEAL_STATES = {"handoff", "closed", "cancelled"}


async def demo_open(caller: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    """Mode-2 dramatization: open a deal with a synthetic counterparty from the
    other side of this market.

    A deal needs a counterparty's ``user_id``, and the showcase cache a visitor
    reads deliberately withholds those — it is anonymous. So a visitor who signs
    in as a persona has no way to name anyone to deal with, and the deal screens
    stay empty through no fault of the data. This picks one server-side instead
    of publishing the ids.

    Only ``is_synthetic`` profiles are ever eligible, and the router gates this to
    ``DEMO_MODE != "off"`` — same contract as :func:`demo_agree`.
    """
    from app.modules.profiles import repository as profiles_repo

    caller_type = caller.get("participant_type")
    mine = config.get_type(caller_type) if caller_type else None
    if mine is None:
        raise ForbiddenError("Your account has no participant type, so it has no side of the market")

    # The complementary side: supply pairs with demand and vice versa, while a
    # facilitator deals with whichever principal side the market defines first.
    wanted = {"supply": "demand", "demand": "supply"}.get(mine.role)
    candidates = [pt for pt in config.participant_types if pt.role == wanted] if wanted else [
        pt for pt in config.participant_types if pt.role in ("supply", "demand")
    ]
    if not candidates:
        raise NotFoundError(f"This market defines no counterpart role for {mine.role}")

    for pt in candidates:
        profiles = await profiles_repo.list_profiles(pt.slug, status="active", limit=500)
        synthetic = [
            p for p in profiles
            if p.get("is_synthetic") and p.get("user_id") and p["user_id"] != caller["_id"]
        ]
        # Only a counterparty the caller could actually deal with (no matching rule
        # blocks the pair), so the walkthrough never opens onto a refusal.
        caller_profile = await profiles_repo.get_profile_by_user(caller["_id"])
        if caller_profile is not None:
            from app.modules.discovery.matching import pair_block_reason

            me: dict[str, Any] = caller_profile
            synthetic = [p for p in synthetic if not await pair_block_reason(config, me, p)]
        if not synthetic:
            continue
        profile = random.choice(synthetic)
        body = SimpleNamespace(
            conversation_id=None,
            counterparty_user_id=profile["user_id"],
            counterparty_user_ids=None,
            context="Opened from the twin walkthrough.",
            facilitator_slots=None,
        )
        deal = await create_deal(caller, body, config)
        deal["counterparty_participant_type"] = pt.slug
        return deal

    raise NotFoundError(
        f"No synthetic counterparty with an account in {', '.join(pt.slug for pt in candidates)} "
        "— import a population first"
    )


# ── small helpers ────────────────────────────────────────────────────────────
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _window(config: MarketplaceConfig) -> timedelta:
    return timedelta(days=config.story_progression.acknowledgment_window_days)


def _disclosure_levels(config: MarketplaceConfig) -> list[str]:
    return list(config.story_progression.disclosure_levels)


def _final_level(config: MarketplaceConfig) -> str:
    return _disclosure_levels(config)[-1]


def _vertical(config: MarketplaceConfig) -> str | None:
    ident = getattr(config, "marketplace", None)
    return getattr(ident, "name", None)


def _serialize(doc: dict[str, Any] | None) -> dict[str, Any]:
    if not doc:
        return {}
    doc = dict(doc)
    if "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    return doc


async def _get_or_404(deal_id: str) -> dict[str, Any]:
    deal = await repo.get_deal(deal_id)
    if not deal:
        raise NotFoundError("Deal not found")
    return deal


def _assert_party(deal: dict[str, Any], user_id: str) -> None:
    if not story.is_party(deal, user_id):
        raise ForbiddenError("Not a party to this deal")


def _assert_principal(deal: dict[str, Any], user_id: str) -> None:
    if story.party_role(deal, user_id) != "principal":
        raise ForbiddenError("Only deal principals can perform this action")


def _assert_not_terminal(deal: dict[str, Any]) -> None:
    if deal.get("status") in TERMINAL_DEAL_STATES:
        raise ConflictError(f"Deal is {deal['status']} and can no longer be modified")


def _instrument_required_fields(config: MarketplaceConfig, instrument: str | None) -> list[str]:
    inst = config.get_instrument(instrument) if instrument else None
    return list(inst.required_fields) if inst else []


# ── state recomputation (milestone status is always derived) ──────────────────
async def _recompute_versions(
    deal: dict[str, Any], config: MarketplaceConfig
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Recompute every version's derived state from responses; persist changed caches.

    Returns (versions, responses).
    """
    versions = await repo.list_versions(str(deal["_id"]))
    responses = await repo.list_responses_for_deal(str(deal["_id"]))
    window = _window(config)
    now = _now()
    for v in versions:
        if v.get("state") == story.SUPERSEDED:
            continue
        derived = story.compute_version_state(v, responses, now=now, window=window)
        if derived != v.get("state"):
            await repo.set_version_state(str(v["_id"]), derived)
            v["state"] = derived
    return versions, responses


def _current_version(versions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The live version = highest-seq non-superseded version."""
    live = [v for v in versions if v.get("state") != story.SUPERSEDED]
    return max(live, key=lambda v: v.get("seq", 0)) if live else None


def _latest_milestone(versions: list[dict[str, Any]]) -> dict[str, Any] | None:
    ms = [v for v in versions if v.get("state") == story.MILESTONE]
    return max(ms, key=lambda v: v.get("seq", 0)) if ms else None


def _next_seq(versions: list[dict[str, Any]]) -> int:
    return (max((v.get("seq", 0) for v in versions), default=0)) + 1


def _seed_system_fields(snapshot: dict[str, Any], deal: dict[str, Any]) -> dict[str, Any]:
    """Fill template fields the parties never hand-annotate — they are facts of the deal
    itself: the chosen instrument, the active principals, and any confirmed facilitators.
    Non-protected, so they survive the Loop-3 gate. Never overrides a contributed value."""
    seeded = dict(snapshot)
    if deal.get("instrument") and not seeded.get("instrument"):
        seeded["instrument"] = {"label": "instrument", "value": deal["instrument"]}
    principals = [
        p for p in deal.get("parties", [])
        if p.get("status") == "active" and p.get("role") == "principal"
    ]
    if principals and not seeded.get("parties"):
        seeded["parties"] = {"label": "parties",
                             "value": [p.get("display_name") or p.get("type_label")
                                       or p.get("participant_type") or p.get("user_id")
                                       for p in principals]}
    confirmed = [
        s for s in deal.get("facilitator_slots", [])
        if s.get("status") == "confirmed" and s.get("user_id")
    ]
    if confirmed and not seeded.get("facilitator_confirmations"):
        seeded["facilitator_confirmations"] = {"label": "facilitator confirmations",
                                                "value": [s.get("role_type") for s in confirmed]}
    return seeded


def _is_final_candidate(deal: dict[str, Any], version: dict[str, Any], config: MarketplaceConfig) -> bool:
    """A version can carry the final Deal-Brief acknowledgment iff it is at the final
    disclosure level, an instrument is chosen, and its snapshot is template-complete."""
    if version.get("disclosure_level") != _final_level(config):
        return False
    result = validate_snapshot(
        _seed_system_fields(version.get("snapshot", {}), deal),
        deal.get("instrument"), _instrument_required_fields(config, deal.get("instrument")),
    )
    return result.complete


def _ack_wording(deal: dict[str, Any], version: dict[str, Any], config: MarketplaceConfig) -> str:
    sp = config.story_progression
    return sp.final_signoff_wording if _is_final_candidate(deal, version, config) else sp.signoff_wording


# ── version composition ───────────────────────────────────────────────────────
async def _compose_and_publish(
    deal: dict[str, Any],
    config: MarketplaceConfig,
    *,
    versions: list[dict[str, Any]],
    text_inputs: list[str],
    composed_from: dict[str, Any],
) -> dict[str, Any]:
    """Compose the next immutable story version and publish it.

    The working snapshot is derived from the deal's responses (source of truth), then run
    through the Loop-3 consent gate: protected, unconsented attributes are redacted before
    publication (integrity rule 5). The narrative is composed from the *published* (redacted)
    snapshot only, with graded Tier-A/Tier-B evidence and the travel-test prompt.
    """
    deal_id = str(deal["_id"])
    disclosure = deal.get("disclosure_level", _disclosure_levels(config)[0])
    # Each party in this market's words; named only past the anonymous stage.
    deal = await _labelled(deal, config)

    responses = await repo.list_responses_for_deal(deal_id)
    consents = await repo.list_consents_for_deal(deal_id)
    working = _seed_system_fields(story.accumulate_snapshot(responses), deal)
    owners = story.attribute_owners(responses)
    published, withheld = story.gate_snapshot(
        working, owners, consents, config.story_progression.protected_attributes, disclosure
    )

    # Tier-B (confirmed market conditions) — only past the anonymous stage, and never fatal.
    ref_block = ""
    if disclosure != _disclosure_levels(config)[0]:
        _, ref_block = await _retrieve_domain_context(" ".join(text_inputs) or disclosure, deal.get("vertical"))
    evidence = composer.grade_evidence(published, ref_block)

    narrative = composer.compose_narrative(deal, published, disclosure, text_inputs, evidence=evidence)
    narrative = await composer.enhance_narrative(narrative, disclosure)

    seq = _next_seq(versions)
    required = story.active_party_ids(deal)
    template_result = validate_snapshot(
        published, deal.get("instrument"), _instrument_required_fields(config, deal.get("instrument"))
    ).to_dict()

    version = {
        "deal_id": deal_id,
        "seq": seq,
        "disclosure_level": disclosure,
        "narrative": narrative,
        "snapshot": published,
        "content_hash": content_hash(disclosure, narrative, published),
        "required_acknowledgers": required,
        "composed_from": composed_from,
        "state": story.PUBLISHED,
        "published_at": _now().isoformat(),
        "template_result": template_result,
        "withheld": withheld,
        "is_final": False,
    }
    return await repo.create_version(version)


# ── creation ──────────────────────────────────────────────────────────────────
PAIR_BLOCKED = (
    "A matching rule blocks this pair and no approved route covers it, so a deal can't start."
)


async def _blocked_pair_among(parties: list[dict[str, Any]], config: MarketplaceConfig) -> bool:
    """True if any two principals with profiles are a pair matching would block.
    The reason is logged, never returned: the blocker screen must not reveal who failed it."""
    from app.modules.discovery.matching import pair_block_reason
    from app.modules.profiles.repository import get_profile_by_user

    found = [await get_profile_by_user(p["user_id"]) for p in parties]
    profiles: list[dict[str, Any]] = [pp for pp in found if pp]
    for i in range(len(profiles)):
        for j in range(i + 1, len(profiles)):
            reason = await pair_block_reason(config, profiles[i], profiles[j])
            if reason:
                logger.info("deal refused: pair %s/%s blocked (%s)",
                            profiles[i].get("_id"), profiles[j].get("_id"), reason)
                return True
    return False


async def _route_among(parties: list[dict[str, Any]], config: MarketplaceConfig) -> dict[str, Any] | None:
    """The first approved route any two principals depend on, or None."""
    from app.modules.discovery.matching import pair_route
    from app.modules.profiles.repository import get_profile_by_user

    found = [await get_profile_by_user(p["user_id"]) for p in parties]
    profiles: list[dict[str, Any]] = [pp for pp in found if pp]
    for i in range(len(profiles)):
        for j in range(i + 1, len(profiles)):
            route = await pair_route(config, profiles[i], profiles[j])
            if route:
                return route
    return None


async def create_deal(user: dict[str, Any], body: Any, config: MarketplaceConfig) -> dict[str, Any]:
    parties: list[dict[str, Any]]

    if body.conversation_id:
        from app.modules.communication import repository as comms_repo

        conv = await comms_repo.get_conversation(body.conversation_id)
        if not conv:
            raise NotFoundError("Conversation not found")
        if user["_id"] not in [p["user_id"] for p in conv.get("participants", [])]:
            raise ForbiddenError("Not a participant in this conversation")
        conversation_id = str(conv["_id"])
        parties = [_principal_party(p["user_id"], p.get("participant_type", "")) for p in conv["participants"]]
    elif body.counterparty_user_id or getattr(body, "counterparty_user_ids", None):
        from app.modules.auth.repository import find_user_by_id

        # n-party (GAP-16): the caller plus one or more counterparties. De-duplicated,
        # caller excluded from the counterparty list.
        raw_ids = list(getattr(body, "counterparty_user_ids", None) or [])
        if body.counterparty_user_id:
            raw_ids.append(body.counterparty_user_id)
        seen: set[str] = {user["_id"]}
        parties = [_principal_party(user["_id"], user.get("participant_type", ""))]
        for cid in raw_ids:
            if not cid or cid in seen:
                continue
            other = await find_user_by_id(cid)
            if not other:
                raise NotFoundError(f"Counterparty not found: {cid}")
            seen.add(other["_id"])
            parties.append(_principal_party(other["_id"], other.get("participant_type", "")))
        conversation_id = None
    else:
        raise AppError("Provide conversation_id, counterparty_user_id, or counterparty_user_ids", 400)

    if len({p["user_id"] for p in parties}) < 2:
        raise AppError("A deal needs at least two distinct principals", 400)

    # A pair a matching rule blocks, from EITHER side and with no approved route, can't
    # start a deal whoever asks (a rule often sits on one side's matching only).
    if await _blocked_pair_among(parties, config):
        raise ForbiddenError(PAIR_BLOCKED)
    route = await _route_among(parties, config)

    deal_doc = {
        "status": "active",
        "vertical": _vertical(config),
        "conversation_id": conversation_id,
        "instrument": None,
        "framework_scenario": getattr(body, "framework_scenario", None),
        "disclosure_level": _disclosure_levels(config)[0],
        "parties": parties,
        "participants": [{"user_id": p["user_id"], "role": p["role"]} for p in parties],
        "facilitator_slots": _facilitator_slots(config),
        "documents": [],
        "context": getattr(body, "context", None) or "",
        "created_by": user["_id"],
        # The approved route the deal depends on (None when no hard rule applied); the
        # brief states it and what it still requires.
        "route": route,
    }
    # The opening story about a party of a reviewing type (story_progression.opening_review_by)
    # is held until that party has read it and struck any line they don't want on the record.
    reviewer = _opening_reviewer(parties, user["_id"], config)
    items = [ln.strip() for ln in (deal_doc["context"] or "").splitlines() if ln.strip()]
    if reviewer and items:
        deal_doc["opening_review"] = {"by": reviewer, "items": items, "status": "pending"}
    deal = await repo.create_deal(deal_doc)

    if reviewer and deal_doc.get("opening_review"):
        await _notify([reviewer], exclude=None, ntype="deal_opening_review",
                      data={"deal_id": str(deal["_id"])})
    else:
        # A match exists → the platform composes the first (anonymous) story version.
        await _compose_and_publish(
            deal,
            config,
            versions=[],
            text_inputs=[deal_doc["context"]] if deal_doc["context"] else [],
            composed_from={"origin": "match"},
        )
        await _notify([p["user_id"] for p in parties], exclude=user["_id"], ntype="deal_created",
                      data={"deal_id": str(deal["_id"])})
    return await _deal_view(str(deal["_id"]), user, config)


def _opening_reviewer(parties: list[dict[str, Any]], opener_id: str, config: MarketplaceConfig) -> str | None:
    """The party whose approval the opening story waits for, or None (review off, or the
    opener is the only party of a reviewing type)."""
    reviewing = set(config.story_progression.opening_review_by)
    return next((p["user_id"] for p in parties
                 if p.get("participant_type") in reviewing and p["user_id"] != opener_id), None)


async def approve_opening(
    deal_id: str, user: dict[str, Any], strike: list[int], config: MarketplaceConfig
) -> dict[str, Any]:
    """The reviewing party approves the opening story, minus any lines they struck; only
    then is the first version composed and shown to the other side. Struck lines never
    reach the record."""
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    _assert_not_terminal(deal)
    review = deal.get("opening_review") or {}
    if review.get("status") != "pending":
        raise ConflictError("There is no opening story waiting for approval")
    if review.get("by") != user["_id"]:
        raise ForbiddenError("Only the party the opening story is about can approve it")
    items = list(review.get("items") or [])
    struck = sorted({i for i in strike or [] if 0 <= i < len(items)})
    kept = [ln for i, ln in enumerate(items) if i not in struck]
    context = "\n".join(kept)
    await repo.update_deal(deal_id, {
        "context": context,
        "opening_review": {"by": review["by"], "status": "approved", "kept": len(kept),
                           "struck": len(struck), "approved_at": _now().isoformat()},
    })
    deal = await _get_or_404(deal_id)
    await _compose_and_publish(
        deal, config, versions=[], text_inputs=[context] if context else [],
        composed_from={"origin": "match", "approved_by": user["_id"], "struck": len(struck)},
    )
    await _notify([p["user_id"] for p in deal.get("parties", [])], exclude=user["_id"],
                  ntype="deal_created", data={"deal_id": deal_id})
    return await _deal_view(deal_id, user, config)


def _principal_party(user_id: str, participant_type: str) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "participant_type": participant_type,
        "role": "principal",
        "joined_seq": 1,
        "exited_seq": None,
        "status": "active",
    }


def _facilitator_slots(config: MarketplaceConfig) -> list[dict[str, Any]]:
    return [
        {"role_type": pt.slug, "status": "needed", "user_id": None, "note": None}
        for pt in config.participant_types
        if pt.role == "facilitator"
    ]


# ── reads / views ──────────────────────────────────────────────────────────────
async def _deal_view(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    """Party-scoped view. Principals see the working chain; facilitators see only the
    current milestone (late joiners never read chain history — trajectory privacy, §7)."""
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    versions, responses = await _recompute_versions(deal, config)
    current = _current_version(versions)
    milestone = _latest_milestone(versions)
    role = story.party_role(deal, user["_id"])

    view = _serialize(deal)
    if "facilitator_slots" in deal:
        view["facilitator_slots"] = _visible_slots(deal["facilitator_slots"], config)
    view["current_version"] = _version_view(deal, current, responses, config) if current else None
    view["current_milestone"] = _version_view(deal, milestone, responses, config) if milestone else None
    if role == "principal":
        view["versions"] = [_version_view(deal, v, responses, config) for v in versions]
    else:
        # facilitator: only the current milestone is visible, and only once audience consent cleared.
        party: dict[str, Any] = next((p for p in deal.get("parties", []) if p["user_id"] == user["_id"]), {})
        if party.get("status") != "active":
            view["current_milestone"] = None
            view["access"] = "pending_audience_consent"
        view["versions"] = []
    view["synthetic"] = await _synthetic_parties(deal)
    view["stage_label"] = config.story_progression.stage_label(
        deal.get("disclosure_level", _disclosure_levels(config)[0]))
    # Once identities are revealed, what each side is called; nothing before.
    if deal.get("disclosure_level", _disclosure_levels(config)[0]) != _disclosure_levels(config)[0]:
        view["party_labels"] = await _party_labels(deal, config)
    review = deal.get("opening_review") or {}
    if review.get("status") == "pending":
        view["context"] = ""
        view["opening_review"] = (review if review.get("by") == user["_id"]
                                  else {"status": "pending", "by": review.get("by")})
    return view


def _version_view(
    deal: dict[str, Any], version: dict[str, Any] | None, responses: list[dict[str, Any]], config: MarketplaceConfig
) -> dict[str, Any] | None:
    if not version:
        return None
    v = _serialize(version)
    v["acknowledged_by"] = sorted(story.effective_acknowledgers(version, responses))
    v["pending_acknowledgers"] = story.pending_acknowledgers(version, responses)
    v["is_final_candidate"] = _is_final_candidate(deal, version, config)
    v["acknowledgment_wording"] = _ack_wording(deal, version, config)
    # Completeness is derived metadata (not part of the content hash), so compute it live
    # against the deal's current instrument (+ auto-seeded system fields) — this reflects a
    # just-set instrument and confirmed facilitators immediately.
    v["template_result"] = validate_snapshot(
        _seed_system_fields(version.get("snapshot", {}), deal), deal.get("instrument"),
        _instrument_required_fields(config, deal.get("instrument")),
    ).to_dict()
    # Loop-3: attributes redacted from this published version pending owner consent.
    v["withheld"] = version.get("withheld", [])
    if not config.story_progression.pending_visibility:
        # pending-visibility is a social-pressure lever, off by default (§8).
        v.pop("pending_acknowledgers", None)
    return v


async def list_deals(user: dict[str, Any], config: MarketplaceConfig) -> list[dict[str, Any]]:
    out = []
    for d in await repo.list_deals_for_user(user["_id"]):
        view = _serialize(d)
        if "facilitator_slots" in d:
            view["facilitator_slots"] = _visible_slots(d["facilitator_slots"], config)
        out.append(view)
    return out


async def get_deal(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    return await _deal_view(deal_id, user, config)


# ── respond: acknowledge / annotate / correct (§5) ──────────────────────────────
async def respond(deal_id: str, user: dict[str, Any], req: Any, config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    _assert_not_terminal(deal)

    party: dict[str, Any] = next((p for p in deal.get("parties", []) if p["user_id"] == user["_id"]), {})
    if party.get("status") != "active":
        raise ForbiddenError("You must be an active party (audience consent pending) to respond")

    versions, _ = await _recompute_versions(deal, config)
    current = _current_version(versions)
    if not current or current.get("state") not in (story.PUBLISHED, story.STALE, story.MILESTONE, story.BLOCKED):
        raise ConflictError("No open version to respond to")

    # Hash-pinning (integrity rule 2): a response must reference the exact content shown.
    if req.content_hash != current.get("content_hash"):
        raise ConflictError("Stale version: the story has changed; refetch before responding")

    if user["_id"] not in current.get("required_acknowledgers", []):
        raise ForbiddenError("You are not a required acknowledger of this version")

    param_updates: list[dict[str, Any]] = [
        p.model_dump() if hasattr(p, "model_dump") else dict(p) for p in getattr(req, "params", [])
    ]
    payload: dict[str, Any] = {"text": getattr(req, "text", None), "params": param_updates}
    await repo.create_response({
        "deal_id": str(deal["_id"]),
        "version_id": str(current["_id"]),
        "content_hash": current["content_hash"],
        "user_id": user["_id"],
        "type": req.type,
        "payload": payload,
    })

    # Does this response actually add content to the story? (any param carrying a value, or note text)
    def _param_has_value(p: dict[str, Any]) -> bool:
        val = p.get("value")
        return val is not None and (not isinstance(val, str) or val.strip() != "")

    has_content = bool(payload.get("text")) or any(_param_has_value(p) for p in param_updates)

    if req.type in ("correct", "annotate") and has_content:
        # Both append a NEW immutable version (never edit): the params were just persisted,
        # so the recomposed working snapshot (derived from responses) picks them up. The new
        # version resets acknowledgment for the changed content.
        await repo.set_version_state(str(current["_id"]), story.SUPERSEDED)
        versions = await repo.list_versions(str(deal["_id"]))
        if req.type == "correct":
            text_inputs = [f"Correction: {payload['text']}"] if payload["text"] else ["A correction was applied."]
            reason = "correction"
        else:
            text_inputs = [payload["text"]] if payload["text"] else []
            reason = "annotation"
        await _compose_and_publish(
            deal, config, versions=versions, text_inputs=text_inputs,
            composed_from={"supersedes": str(current["_id"]), "reason": reason},
        )
        await _notify(story.active_party_ids(deal), exclude=None, ntype="deal_version_superseded",
                      data={"deal_id": deal_id})
    else:
        # acknowledge (or an empty annotate): recompute; react if a milestone is reached.
        versions, responses = await _recompute_versions(deal, config)
        refreshed = await repo.get_version(str(current["_id"]))
        if refreshed and refreshed.get("state") == story.MILESTONE:
            await _on_milestone_reached(deal, refreshed, config)

    return await _deal_view(deal_id, user, config)


async def _on_milestone_reached(deal: dict[str, Any], version: dict[str, Any], config: MarketplaceConfig) -> None:
    await _notify(story.active_party_ids(deal), exclude=None, ntype="deal_milestone",
                  data={"deal_id": str(deal["_id"]), "seq": version.get("seq")})
    # GAP-7 injection trigger: once the deal is in assembly (deal_context), search facilitators
    # for any still-needed role slot and attach candidates. Non-fatal.
    if deal.get("disclosure_level") == _final_level(config):
        try:
            await _autofill_facilitator_candidates(deal, config)
        except Exception:
            logger.info("facilitator autofill skipped", exc_info=True)
    # Final Deal Brief: a template-complete, final-level milestone acknowledged by all.
    if _is_final_candidate(deal, version, config):
        await _finalize_brief(deal, version, config)


# ── advance / continue: compose the next version from queued annotations ─────────
async def advance(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    _assert_not_terminal(deal)

    versions, responses = await _recompute_versions(deal, config)
    milestone = _latest_milestone(versions)
    if not milestone:
        raise ConflictError("No milestone yet; the current version must be acknowledged first")
    current = _current_version(versions)
    if current and current.get("state") != story.MILESTONE:
        raise ConflictError("The current version is still open; nothing to advance from")

    # Queued annotations pinned to the milestone become narrative inputs (their params are
    # already in the responses, so the recomposed snapshot picks them up automatically).
    annos = [
        r for r in responses
        if r.get("version_id") == str(milestone["_id"]) and r.get("type") == "annotate"
    ]
    text_inputs = [a["payload"].get("text") for a in annos if a.get("payload", {}).get("text")]

    await _compose_and_publish(
        deal, config, versions=versions,
        text_inputs=text_inputs or ["Continuing from the last milestone."],
        composed_from={"from_milestone": str(milestone["_id"]), "annotations": [str(a["_id"]) for a in annos]},
    )
    return await _deal_view(deal_id, user, config)


# ── consent: disclosure advance / audience expansion (§4) ────────────────────────
async def consent(deal_id: str, user: dict[str, Any], req: Any, config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    _assert_not_terminal(deal)

    scope = req.scope
    if scope == "disclosure_advance":
        _assert_principal(deal, user["_id"])
        levels = _disclosure_levels(config)
        target = req.target or story.next_disclosure_level(deal.get("disclosure_level", levels[0]), levels)
        if not target:
            raise ConflictError("Already at the maximum disclosure level")
        versions, _ = await _recompute_versions(deal, config)
        if not _latest_milestone(versions):
            raise ConflictError("Disclosure can only advance after the first milestone is reached")

        await repo.create_consent({"deal_id": deal_id, "user_id": user["_id"], "scope": scope, "target": target})
        consents = await repo.list_consents_for_deal(deal_id)
        if story.all_principals_consented(deal, consents, scope=scope, target=target):
            deal = await repo.update_deal(deal_id, {"disclosure_level": target}) or deal
            await _compose_and_publish(
                deal, config, versions=versions,
                text_inputs=[config.story_progression.agreed_text(target)],
                composed_from={"disclosure_advance": target},
            )
            await _notify(story.active_party_ids(deal), exclude=None, ntype="deal_disclosure_advanced",
                          data={"deal_id": deal_id, "level": target})

    elif scope == "audience_expansion":
        _assert_principal(deal, user["_id"])
        target = req.target
        if not target:
            raise AppError("audience_expansion consent requires the joining party's user id as target", 400)
        await repo.create_consent({"deal_id": deal_id, "user_id": user["_id"], "scope": scope, "target": target})
        consents = await repo.list_consents_for_deal(deal_id)
        if story.all_principals_consented(deal, consents, scope=scope, target=target):
            parties = deal.get("parties", [])
            for p in parties:
                if p["user_id"] == target and p.get("status") == "pending_audience_consent":
                    p["status"] = "active"
            await repo.update_deal(deal_id, {"parties": parties})
            await _notify([target], exclude=None, ntype="deal_audience_granted", data={"deal_id": deal_id})

    else:  # attribute consent (Loop-3) — authorize disclosing one protected attribute
        if not req.target:
            raise AppError("attribute consent requires the attribute key as target", 400)
        # Scope the consent to the current disclosure level, so a wider future audience must
        # re-consent (the §4 per-audience rule). The owner authorizes only their own attribute.
        await repo.create_consent({
            "deal_id": deal_id, "user_id": user["_id"], "scope": scope,
            "target": req.target, "level": deal.get("disclosure_level"),
        })
        # Recompose: supersede the current version so the now-consented value can appear
        # (the gate re-runs; the value flows in from responses).
        versions, _ = await _recompute_versions(deal, config)
        current = _current_version(versions)
        if current and current.get("state") != story.SUPERSEDED:
            await repo.set_version_state(str(current["_id"]), story.SUPERSEDED)
            versions = await repo.list_versions(deal_id)
            await _compose_and_publish(
                deal, config, versions=versions,
                text_inputs=[f"Attribute '{req.target}' cleared for disclosure."],
                composed_from={"supersedes": str(current["_id"]), "reason": "attribute_consent", "attribute": req.target},
            )

    return await _deal_view(deal_id, user, config)


# ── instrument selection (unlocks template completeness) ─────────────────────────
async def set_instrument(deal_id: str, user: dict[str, Any], instrument: str, config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    _assert_not_terminal(deal)
    if not config.get_instrument(instrument):
        valid = ", ".join(i.name for i in config.instruments())
        raise AppError(f"Unknown deal instrument '{instrument}'. Valid: {valid}", 400)
    await repo.update_deal(deal_id, {"instrument": instrument})
    return await _deal_view(deal_id, user, config)


# ── facilitator slots + injection (GAP-7) ────────────────────────────────────────
def _facilitator_availability(fields: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any] | None:
    """Surface a facilitator's queue/availability signal, if their profile carries
    one (GAP-19: 'the 4-month queue that is really an 8-week booking for
    pre-reviewed packages'). Two conventional field names, generic across
    verticals — no schema change needed, this just knows to look for them:
      * ``queue_depth``    — a number (whatever unit the vertical documents, e.g.
                              business days of backlog).
      * ``available_from`` — an ISO date the facilitator can next take new work.

    Neither field is a live queue-management or booking integration — that stays
    out of scope (Tier C: no real-time queue estimation, no slot discovery or
    booking against an external system). What this derives *is* in scope: a
    self-reported date is not, on its own, comparable across candidates, so a
    stale or malformed value would silently break ranking. ``days_until_available``
    normalizes it — 0 once the date has passed (the facilitator reads as free
    today, not "was free three weeks ago") — into the number ``_availability_sort_key``
    actually ranks on; an unparseable ``available_from`` is dropped rather than
    passed through as noise a caller might display or sort on directly.

    Returns None when neither field yields a usable signal, so callers can omit
    the key entirely rather than showing an empty availability block.
    """
    queue_depth = fields.get("queue_depth")
    available_from = fields.get("available_from")
    out: dict[str, Any] = {}
    if isinstance(queue_depth, (int, float)) and not isinstance(queue_depth, bool):
        out["queue_depth"] = queue_depth
    parsed = story._as_dt(available_from)
    if parsed is not None:
        out["available_from"] = available_from
        out["days_until_available"] = max(0, (parsed - (now or _now())).days)
    return out or None


def _availability_sort_key(entry: dict[str, Any]) -> tuple[float, float]:
    """More-available facilitators sort first: fewer days until available (0 = free
    today), then a shallower queue as the tie-break. A candidate missing one or
    both signals sorts after every candidate that reports it — partial
    availability data is still more useful than none, so it must not tie with
    "unknown" at the same rank."""
    avail = entry.get("availability") or {}
    return (
        avail.get("days_until_available", float("inf")),
        avail.get("queue_depth", float("inf")),
    )


def _facilitator_types(config: MarketplaceConfig) -> set[str]:
    return {pt.slug for pt in config.participant_types if pt.role == "facilitator"}


def _assert_facilitator_type(role_type: str, config: MarketplaceConfig) -> None:
    """A facilitator search may only name one of this market's facilitator types; any other
    participant type is refused rather than searched."""
    if role_type not in _facilitator_types(config):
        raise AppError(f"'{role_type}' is not a facilitator type in this market", 400)


async def _assert_active_facilitator(user_id: str, role_type: str) -> None:
    """Only a participant with an active profile of ``role_type`` can fill that slot, so a
    principal cannot bring some other account into the deal as a facilitator."""
    from app.modules.profiles.repository import get_profile_by_user

    prof = await get_profile_by_user(user_id)
    if not prof or prof.get("participant_type") != role_type or prof.get("status") != "active":
        raise AppError(f"That participant is not an active {role_type} in this market", 400)


def _visible_candidate_fields(
    fields: dict[str, Any], role_type: str, config: MarketplaceConfig
) -> dict[str, Any]:
    """What a deal principal may read of a facilitator candidate: what anyone may read of a
    stranger (``visible_fields``, relation ``other``), since a candidate has opted in to
    nothing yet. A type with no schema shows nothing."""
    from app.engine.visibility_engine import visible_fields

    return visible_fields(config, {"participant_type": role_type, "fields": fields or {}}, "other")


def _candidate_entry(
    *, profile_id: Any, user_id: Any, score: float, fields: dict[str, Any],
    role_type: str, config: MarketplaceConfig,
) -> dict[str, Any]:
    """One candidate as it may be returned or stored. Availability is derived from the
    visible fields only, so it can never carry a value the viewer may not read."""
    visible = _visible_candidate_fields(fields, role_type, config)
    entry: dict[str, Any] = {"profile_id": profile_id, "user_id": user_id, "score": score, "fields": visible}
    availability = _facilitator_availability(visible)
    if availability:
        entry["availability"] = availability
    return entry


def _visible_slots(slots: list[dict[str, Any]], config: MarketplaceConfig) -> list[dict[str, Any]]:
    """Facilitator slots as a deal view returns them: stored candidates are filtered on read,
    which also covers candidates stored before they were filtered on write."""
    out = []
    for slot in slots:
        cands = slot.get("candidates")
        if cands:
            role_type = str(slot.get("role_type", ""))
            slot = {**slot, "candidates": [
                _candidate_entry(profile_id=c.get("profile_id"), user_id=c.get("user_id"),
                                 score=c.get("score", 0), fields=c.get("fields") or {},
                                 role_type=role_type, config=config)
                for c in cands]}
        out.append(slot)
    return out


async def search_facilitators(
    deal: dict[str, Any], role_type: str, config: MarketplaceConfig, *, limit: int = 5
) -> list[dict[str, Any]]:
    """Deal → ranked facilitator candidates of ``role_type`` (semantic search over that
    facilitator type's profiles, keyed off the deal's current story). Non-fatal → []."""
    try:
        from app.modules.ai.embedding_client import get_embedding
        from app.modules.discovery import vector_service
    except Exception:
        return []
    versions = await repo.list_versions(str(deal["_id"]))
    ref = _latest_milestone(versions) or _current_version(versions) or {}
    text = ref.get("narrative") or deal.get("context") or role_type
    try:
        embedding = await get_embedding(str(text)[:4000])
        hits = await vector_service.search_profile_vectors_strict(
            embedding, participant_types=[role_type], limit=limit
        )
    except Exception:
        logger.info("facilitator search unavailable", exc_info=True)
        return []
    out: list[dict[str, Any]] = [
        _candidate_entry(
            profile_id=h.get("id"),
            user_id=(h.get("profile") or {}).get("user_id"),
            score=round(float(h.get("score", 0)), 3),
            fields=(h.get("profile") or {}).get("fields") or {},
            role_type=role_type, config=config,
        )
        for h in hits
    ]
    # Semantic score leads; among near-ties (rounded to 3dp above, so real ties are
    # common) the more available candidate breaks it (GAP-19) — this path previously
    # left vector order untouched, so availability never affected it at all.
    out.sort(key=lambda c: (-c["score"], _availability_sort_key(c)))
    return out


async def search_facilitators_by_name(
    role_type: str, name: str, config: MarketplaceConfig, *, limit: int = 10
) -> list[dict[str, Any]]:
    """Find facilitator profiles of ``role_type`` whose company name matches ``name``
    (case-insensitive substring). A direct lookup — no semantic ranking. Non-fatal → [].
    Matches only a company name the caller may read, so a hidden one cannot be guessed."""
    needle = name.strip().lower()
    if not needle:
        return []
    try:
        from app.modules.profiles import repository as profiles_repo

        profiles = await profiles_repo.list_profiles(role_type, status="active", limit=200)
    except Exception:
        logger.info("facilitator name search unavailable", exc_info=True)
        return []
    out: list[dict[str, Any]] = []
    for prof in profiles:
        visible = _visible_candidate_fields(prof.get("fields") or {}, role_type, config)
        company = str(visible.get("company_name") or "")
        if needle in company.lower():
            out.append(_candidate_entry(
                profile_id=prof.get("_id") or prof.get("id"),
                user_id=prof.get("user_id"),
                score=1.0 if company.lower() == needle else 0.9,
                fields=visible, role_type=role_type, config=config,
            ))
        if len(out) >= limit:
            break
    # Best (exact) matches first; among ties, the more available candidate breaks
    # the tie (GAP-19) — a facilitator who can start sooner is the more useful
    # candidate. Previously only queue_depth broke the tie, so a candidate with a
    # concrete available_from but no queue_depth ranked identically to one with no
    # availability data at all; _availability_sort_key accounts for both.
    out.sort(key=lambda c: (-c["score"], _availability_sort_key(c)))
    return out


async def _autofill_facilitator_candidates(deal: dict[str, Any], config: MarketplaceConfig) -> None:
    """Search candidates for each still-needed facilitator slot and attach them (trigger)."""
    slots = list(deal.get("facilitator_slots", []))
    changed = False
    facilitator_types = _facilitator_types(config)
    for slot in slots:
        if slot.get("role_type") not in facilitator_types:
            continue
        if slot.get("status") == "needed" and not slot.get("candidates"):
            cands = await search_facilitators(deal, slot["role_type"], config, limit=5)
            if cands:
                slot["candidates"] = cands
                slot["status"] = "searching"
                changed = True
    if changed:
        await repo.update_deal(str(deal["_id"]), {"facilitator_slots": slots})


async def facilitator_candidates(
    deal_id: str, user: dict[str, Any], role_type: str, config: MarketplaceConfig,
    *, name: str | None = None,
) -> dict[str, Any]:
    """On-demand facilitator search for a role slot (principal-only). With ``name``, match
    by company name; otherwise rank semantically against the deal's story."""
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    _assert_facilitator_type(role_type, config)
    if name and name.strip():
        candidates = await search_facilitators_by_name(role_type, name, config)
    else:
        candidates = await search_facilitators(deal, role_type, config)
    return {"role_type": role_type, "candidates": candidates}


async def demo_agree(deal_id: str, caller: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    """Mode-2 dramatization: make the *other* parties agree with the current state so one
    person can drive a whole deal solo. Best-effort and idempotent — each synthetic action is
    wrapped so a no-op (already consented, already at level) never fails the whole call.

    It (1) mirrors any disclosure-advance consent to every principal, (2) admits any pending
    facilitator on behalf of every principal, and (3) acknowledges the current version for every
    required acknowledger who hasn't. It never *initiates* a reveal the human didn't start.
    """
    from types import SimpleNamespace

    deal = await _get_or_404(deal_id)
    caller_id = caller["_id"]

    # 0) An opening story held for the other side's approval: approve it as written.
    review = deal.get("opening_review") or {}
    if review.get("status") == "pending" and review.get("by") != caller_id:
        await approve_opening(deal_id, {"_id": review["by"]}, [], config)
        deal = await _get_or_404(deal_id)

    def _principals(d: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"_id": p["user_id"], "participant_type": p.get("participant_type")}
                for p in story.active_parties(d, role="principal")]

    async def _try(coro) -> None:
        try:
            await coro
        except Exception:  # dramatization is best-effort
            logger.info("demo_agree sub-action skipped", exc_info=True)

    # 1) Mirror disclosure-advance consents the human already started.
    consents = await repo.list_consents_for_deal(deal_id)
    adv_targets = {str(c["target"]) for c in consents if c.get("scope") == "disclosure_advance" and c.get("target")}
    for target in sorted(adv_targets):
        for p in _principals(deal):
            already = any(c.get("scope") == "disclosure_advance" and c.get("target") == target
                          and c.get("user_id") == p["_id"] for c in consents)
            if not already:
                await _try(consent(deal_id, p, SimpleNamespace(scope="disclosure_advance", target=target), config))

    # 2) Admit any pending facilitator on behalf of every principal.
    deal = await _get_or_404(deal_id)
    pending = [p["user_id"] for p in deal.get("parties", []) if p.get("status") == "pending_audience_consent"]
    consents = await repo.list_consents_for_deal(deal_id)
    for fac in pending:
        for p in _principals(deal):
            already = any(c.get("scope") == "audience_expansion" and c.get("target") == fac
                          and c.get("user_id") == p["_id"] for c in consents)
            if not already:
                await _try(consent(deal_id, p, SimpleNamespace(scope="audience_expansion", target=fac), config))

    # 3) Acknowledge the (possibly new) current version for every required acknowledger.
    view = await _deal_view(deal_id, caller, config)
    cur = view.get("current_version") or {}
    chash = cur.get("content_hash")
    acked = set(cur.get("acknowledged_by") or [])
    for uid in cur.get("required_acknowledgers") or []:
        if uid == caller_id or uid in acked or not chash:
            continue
        await _try(respond(deal_id, {"_id": uid}, SimpleNamespace(
            type="acknowledge", content_hash=chash, text=None, params=[]), config))

    return await _deal_view(deal_id, caller, config)


async def set_facilitator(deal_id: str, user: dict[str, Any], req: Any, config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    _assert_not_terminal(deal)
    _assert_facilitator_type(req.role_type, config)
    if req.user_id is not None:
        await _assert_active_facilitator(req.user_id, req.role_type)

    slots = list(deal.get("facilitator_slots", []))
    slot = next((s for s in slots if s.get("role_type") == req.role_type), None)
    if slot is None:
        slot = {"role_type": req.role_type, "status": "needed", "user_id": None, "note": None}
        slots.append(slot)
    slot["status"] = req.status
    if req.user_id is not None:
        slot["user_id"] = req.user_id
    if req.note is not None:
        slot["note"] = req.note

    parties = list(deal.get("parties", []))
    participants = list(deal.get("participants", []))
    if req.status == "confirmed" and req.user_id and not story.is_party(deal, req.user_id):
        # Injection = a party-set edit. The joiner starts PENDING audience-expansion consent;
        # they read nothing until every principal consents (§7).
        versions = await repo.list_versions(deal_id)
        parties.append({
            "user_id": req.user_id,
            "participant_type": req.role_type,
            "role": "facilitator",
            "joined_seq": _next_seq(versions),
            "exited_seq": None,
            "status": "pending_audience_consent",
        })
        participants.append({"user_id": req.user_id, "role": "facilitator"})

    await repo.update_deal(deal_id, {"facilitator_slots": slots, "parties": parties, "participants": participants})
    if req.status == "confirmed" and req.user_id:
        await _notify(story.principal_ids(deal), exclude=None, ntype="deal_facilitator_pending",
                      data={"deal_id": deal_id, "facilitator": req.user_id})
    return await _deal_view(deal_id, user, config)


# ── reopen / revive / handoff / cancel ───────────────────────────────────────────
async def reopen(deal_id: str, user: dict[str, Any], matter: str | None, config: MarketplaceConfig) -> dict[str, Any]:
    """Flag a settled matter for revision: a new version, never a rewrite. Allowed after
    handoff too (the Deal Brief tells the parties to reopen from the deal page); the deal
    goes back to active. Only closed and cancelled deals are beyond reopening."""
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    if deal.get("status") in TERMINAL_DEAL_STATES - {"handoff"}:
        raise ConflictError(f"Deal is {deal['status']} and can no longer be modified")
    versions, _ = await _recompute_versions(deal, config)
    milestone = _latest_milestone(versions)
    if not milestone:
        raise ConflictError("Nothing to reopen: no milestone exists")
    await _compose_and_publish(
        deal, config, versions=versions,
        text_inputs=[f"Reopened: {matter}" if matter else "A settled matter was reopened."],
        composed_from={"reopen_of": str(milestone["_id"]), "matter": matter},
    )
    if deal.get("status") in ("brief_ready", "handoff"):
        await repo.update_deal(deal_id, {"status": "active"})
    await _notify(story.active_party_ids(deal), exclude=user["_id"], ntype="deal_reopened",
                  data={"deal_id": deal_id, "matter": matter or ""})
    return await _deal_view(deal_id, user, config)


async def revive_version(deal_id: str, version_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    _assert_not_terminal(deal)
    version = await repo.get_version(version_id)
    if not version or version.get("deal_id") != deal_id:
        raise NotFoundError("Version not found")
    # No timeout ever closes a deal (rule 8): a stale version is always revivable.
    await repo.set_version_state(version_id, story.PUBLISHED, {"published_at": _now().isoformat()})
    responses = await repo.list_responses_for_deal(deal_id)
    await _notify(story.pending_acknowledgers(version, responses), exclude=None,
                  ntype="deal_version_revived", data={"deal_id": deal_id, "version_id": version_id})
    return await _deal_view(deal_id, user, config)


async def handoff(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    if deal.get("status") != "brief_ready":
        raise ConflictError("The final Deal Brief must be reached before handoff")
    await repo.update_deal(deal_id, {"status": "handoff"})
    await _notify(story.active_party_ids(deal), exclude=user["_id"], ntype="deal_handoff",
                  data={"deal_id": deal_id})
    return await _deal_view(deal_id, user, config)


async def cancel(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_principal(deal, user["_id"])
    if deal.get("status") in TERMINAL_DEAL_STATES:
        raise ConflictError(f"Deal is already {deal['status']}")
    await repo.update_deal(deal_id, {"status": "cancelled"})
    await _notify(story.active_party_ids(deal), exclude=user["_id"], ntype="deal_cancelled",
                  data={"deal_id": deal_id})
    return await _deal_view(deal_id, user, config)


# ── party exit (§7) ──────────────────────────────────────────────────────────────
async def exit_deal(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    """A party leaves the deal (§7). They drop from future required-acknowledger sets;
    existing acknowledgments remain (history is immutable). If all principals exit the deal
    closes; a facilitator leaving merely reopens their slot. A party exit can also unblock a
    stalled version, so version states are recomputed afterward.
    """
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    _assert_not_terminal(deal)

    versions = await repo.list_versions(deal_id)
    at_seq = max((v.get("seq", 0) for v in versions), default=0)

    parties = list(deal.get("parties", []))
    role = story.party_role(deal, user["_id"])
    for p in parties:
        if p["user_id"] == user["_id"] and p.get("status") != "exited":
            p["status"] = "exited"
            p["exited_seq"] = at_seq

    # Facilitator exit reopens their slot.
    slots = list(deal.get("facilitator_slots", []))
    if role == "facilitator":
        for s in slots:
            if s.get("user_id") == user["_id"]:
                s["status"] = "needed"
                s["user_id"] = None
                s.pop("candidates", None)

    updates: dict[str, Any] = {"parties": parties, "facilitator_slots": slots}
    # All principals gone → the deal closes (the only terminal state besides handoff).
    remaining_principals = [p for p in parties if p.get("role") == "principal" and p.get("status") == "active"]
    if not remaining_principals:
        updates["status"] = "closed"
    await repo.update_deal(deal_id, updates)

    await _notify(story.active_party_ids(deal), exclude=user["_id"], ntype="deal_party_exited",
                  data={"deal_id": deal_id, "party": user["_id"]})

    # Removing a required acknowledger may complete a previously-stalled version.
    deal = await _get_or_404(deal_id)
    if deal.get("status") not in TERMINAL_DEAL_STATES:
        vers, _ = await _recompute_versions(deal, config)
        current = _current_version(vers)
        refreshed = await repo.get_version(str(current["_id"])) if current else None
        if refreshed and refreshed.get("state") == story.MILESTONE:
            await _on_milestone_reached(deal, refreshed, config)
    return await _deal_view(deal_id, user, config)


# ── reminder cadence sweep (§8 / §11 config) ─────────────────────────────────────
async def run_reminder_sweep(config: MarketplaceConfig) -> dict[str, int]:
    """Send acknowledgment reminders for open versions per the configured cadence.

    Idempotent per (version, threshold) via ``reminders_sent`` on the version. Intended to be
    driven on a schedule (the ARQ cron ``deal_reminder_sweep``); also exposed as an admin op.
    """
    cadence = sorted({int(d) for d in config.story_progression.reminder_cadence_days})
    now = _now()
    deals = await repo.list_active_deals()
    reminded = 0
    for deal in deals:
        did = str(deal["_id"])
        versions = await repo.list_versions(did)
        current = _current_version(versions)
        if not current or current.get("state") not in (story.PUBLISHED, story.STALE):
            continue
        published_at = story._as_dt(current.get("published_at"))
        if not published_at:
            continue
        responses = await repo.list_responses_for_deal(did)
        pending = story.pending_acknowledgers(current, responses)
        if not pending:
            continue
        days = (now - published_at).days
        already = set(current.get("reminders_sent", []))
        due = [t for t in cadence if days >= t and t not in already]
        if not due:
            continue
        await _notify(pending, exclude=None, ntype="deal_ack_reminder",
                      data={"deal_id": did, "version_id": str(current["_id"]), "days": days,
                            "pending": len(pending)})
        await repo.set_version_state(
            str(current["_id"]), current["state"], {"reminders_sent": sorted(already | set(due))}
        )
        reminded += 1
    return {"deals_scanned": len(deals), "reminders_sent": reminded}


# ── final Deal Brief render (GAP-5) ──────────────────────────────────────────────
async def _finalize_brief(deal: dict[str, Any], version: dict[str, Any], config: MarketplaceConfig) -> None:
    versions = await repo.list_versions(str(deal["_id"]))
    responses = await repo.list_responses_for_deal(str(deal["_id"]))
    provenance = [
        {
            "seq": v.get("seq"),
            "disclosure_level": v.get("disclosure_level"),
            "acknowledged_by": sorted(story.effective_acknowledgers(v, responses)),
        }
        for v in versions
        if v.get("state") == story.MILESTONE
    ]
    citations, ref_block = await _retrieve_domain_context(version.get("narrative", ""), deal.get("vertical"))
    markdown = composer.render_brief_markdown(
        await _labelled(deal, config), version, ref_block, provenance,
        stage_labels={lv: config.story_progression.stage_label(lv) for lv in _disclosure_levels(config)},
    )
    brief = {"markdown": markdown, "citations": citations, "generated_at": _now().isoformat()}
    await repo.set_version_state(str(version["_id"]), story.MILESTONE, {"is_final": True, "brief": brief})
    await repo.update_deal(str(deal["_id"]), {"status": "brief_ready"})
    await _notify(story.active_party_ids(deal), exclude=None, ntype="deal_brief_ready",
                  data={"deal_id": str(deal["_id"])})


async def get_brief(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    deal = await _get_or_404(deal_id)
    _assert_party(deal, user["_id"])
    versions = await repo.list_versions(deal_id)
    final = next((v for v in versions if v.get("is_final")), None)
    if not final or not final.get("brief"):
        raise NotFoundError("No final Deal Brief has been reached yet")
    brief = dict(final["brief"])
    if await _synthetic_parties(deal):
        brief["markdown"] = SYNTHETIC_STAMP + "\n\n" + (brief.get("markdown") or "")
        brief["synthetic"] = True
    return brief


# Every brief a reader gets passes through get_brief, so the mark is stamped here and no
# caller can skip it: synthetic content shown anywhere must say so to the person viewing it.
SYNTHETIC_STAMP = (
    "> **SYNTHETIC.** The parties in this brief are synthetic, generated for a demo. "
    "Nothing in it concerns a real person or business, and it is not a record of a real deal."
)


async def _party_labels(deal: dict[str, Any], config: MarketplaceConfig) -> dict[str, str]:
    """What each principal is called once identities are revealed (profiles/labels.py)."""
    from app.modules.profiles.labels import party_label
    from app.modules.profiles.repository import get_profile_by_user

    from app.engine.visibility_engine import Relation, visible_fields

    # Every party of the deal reads the same labels, so a label may use only what the parties
    # may read of each other: public fields, and contact and shared ones once opted in.
    final = _final_level(config)
    out: dict[str, str] = {}
    for p in deal.get("parties", []):
        prof = await get_profile_by_user(p.get("user_id"))
        if prof:
            as_party = {**prof, "participant_type": p.get("participant_type")}
            relation: Relation = ("counterparty_revealed"
                        if deal.get("disclosure_level") == final and p.get("user_id") in story.active_party_ids(deal)
                        else "other")
            out[p["user_id"]] = party_label(config, {**as_party, "fields": visible_fields(config, as_party, relation)})
    return out


async def _labelled(deal: dict[str, Any], config: MarketplaceConfig) -> dict[str, Any]:
    """The deal with each party's ``type_label`` (this market's word for its type) and,
    past the anonymous stage only, its ``display_name``."""
    from app.modules.profiles.labels import type_name

    first = _disclosure_levels(config)[0]
    past_first = deal.get("disclosure_level", first) != first
    names = await _party_labels(deal, config) if past_first else {}
    parties = []
    for p in deal.get("parties", []):
        q = {**p, "type_label": type_name(config, p.get("participant_type") or "")}
        if p.get("user_id") in names:
            q["display_name"] = names[p["user_id"]]
        parties.append(q)
    await _party_pictures(deal, parties, config, past_first)
    return {**deal, "parties": parties}


async def _party_pictures(
    deal: dict[str, Any], parties: list[dict[str, Any]], config: MarketplaceConfig, past_first: bool
) -> None:
    """Each party's ``picture`` (files/picture.py). At the first, anonymous stage there is none:
    a picture identifies the party as surely as the name that stage leaves out."""
    from app.engine.visibility_engine import Viewer, visible_fields
    from app.modules.files.picture import attach_pictures, no_picture
    from app.modules.profiles.repository import get_profile_by_user

    if not past_first:
        for q in parties:
            q["picture"] = no_picture()
        return
    rows = []
    for q in parties:
        prof = await get_profile_by_user(str(q.get("user_id") or "")) or {}
        as_party = {**prof, "participant_type": q.get("participant_type") or ""}
        # Every party reads the same pictures: public fields only, which is where the mark is.
        rows.append(({"participant_type": as_party["participant_type"],
                      "fields": visible_fields(config, as_party, "other") if prof else {}}, prof, q))
    await attach_pictures(config, Viewer(), [(e, p) for e, p, _ in rows], deal_revealed=True)
    for entry, _, q in rows:
        q["picture"] = entry["picture"]


async def _synthetic_parties(deal: dict[str, Any]) -> bool:
    """True if any party of the deal is a synthetic profile."""
    from app.modules.profiles.repository import get_profile_by_user

    for p in deal.get("parties", []):
        prof = await get_profile_by_user(p.get("user_id"))
        if prof and prof.get("is_synthetic"):
            return True
    return False


# ── infra ────────────────────────────────────────────────────────────────────────
async def _retrieve_domain_context(text: str, vertical: str | None) -> tuple[list[dict], str]:
    """Pull curated domain context (rate benchmarks, escape hatches) from the reference
    library for the value-drivers section. Non-fatal."""
    try:
        from app.modules.ai.embedding_client import get_embedding
        from app.modules.knowledge import search_reference_library

        embedding = await get_embedding((text or "")[:4000])
        hits = await search_reference_library(embedding, top_k=5, vertical=vertical)
        citations = [
            {"id": h.get("id"), "score": round(float(h.get("score", 0)), 3),
             "source_layer": (h.get("metadata") or {}).get("source_layer")}
            for h in hits
        ]
        ref_block = "\n\n".join(h["chunk_text"] for h in hits)
        return citations, ref_block
    except Exception:
        logger.info("Deal Brief domain-context retrieval unavailable; continuing without it", exc_info=True)
        return [], ""


async def _notify(user_ids: list[str], *, exclude: str | None, ntype: str, data: dict) -> None:
    try:
        from app.modules.notifications.service import create_notification

        for uid in dict.fromkeys(user_ids):  # de-dupe, preserve order
            if uid and uid != exclude:
                await create_notification(user_id=uid, notification_type=ntype, data=data)
    except Exception:
        logger.warning("Deal notification failed (non-fatal)", exc_info=True)


# ── Risk register ───────────────────────────────────────────────────────────

_STALE_AFTER_DAYS = 14


async def deal_risks(deal_id: str, user: dict[str, Any], config: MarketplaceConfig) -> list[dict[str, Any]]:
    """What could stop this deal, derived from its own state.

    Nothing here is stored or scored by a model: each risk is a fact about the
    deal — an unacknowledged version, a required field still empty, a facilitator
    slot nobody filled — restated as the thing it puts at risk. That keeps the
    register honest when a deal moves, because there is no second copy to update.
    """
    view = await _deal_view(deal_id, user, config)
    risks: list[dict[str, Any]] = []

    current = view.get("current_version") or {}
    pending = current.get("pending_acknowledgers") or []
    if pending:
        risks.append({
            "severity": "med",
            "label": "Unacknowledged version",
            "detail": f"{len(pending)} party(ies) have not acknowledged the current version.",
            "mitigation": "The deal cannot advance until every required party acknowledges.",
            "source": "story_versions",
        })

    template = current.get("template_result") or {}
    missing = template.get("missing") or template.get("missing_fields") or []
    if missing:
        risks.append({
            "severity": "high" if len(missing) > 2 else "med",
            "label": "Incomplete instrument",
            "detail": f"{len(missing)} required field(s) unset: {', '.join(map(str, missing[:5]))}.",
            "mitigation": "Complete them before handoff; the brief is not binding while they are blank.",
            "source": "instrument template",
        })

    if not view.get("instrument"):
        risks.append({
            "severity": "med",
            "label": "No instrument chosen",
            "detail": "The deal has no instrument, so no template governs what must be agreed.",
            "mitigation": "Set one — it decides the required fields and the completeness check.",
            "source": "deal",
        })

    parties = view.get("parties") or []
    needed = [p for p in parties if p.get("status") == "needed"]
    if needed:
        risks.append({
            "severity": "med",
            "label": "Facilitator slot unfilled",
            "detail": f"{len(needed)} slot(s) still marked needed: "
                      f"{', '.join(str(p.get('role_type') or '?') for p in needed[:4])}.",
            "mitigation": "Confirm or waive each slot; an unfilled slot blocks the milestone.",
            "source": "deal parties",
        })

    if view.get("access") == "pending_audience_consent":
        risks.append({
            "severity": "low",
            "label": "Awaiting audience consent",
            "detail": "A facilitator is on the deal but cannot see the milestone yet.",
            "mitigation": "Principals consent to the audience before the facilitator can act.",
            "source": "consent_records",
        })

    principals = [p for p in parties if (p.get("role") or p.get("party_role")) == "principal"]
    if len(principals) == 2:
        risks.append({
            "severity": "low",
            "label": "Single counterparty",
            "detail": "Two principals: no alternative counterparty is engaged on this matter.",
            "mitigation": "The twin can hold a shadow match for continuity if this one lapses.",
            "source": "deal parties",
        })

    withheld = current.get("withheld") or []
    if withheld:
        risks.append({
            "severity": "low",
            "label": "Withheld attributes",
            "detail": f"{len(withheld)} attribute(s) redacted from the published version.",
            "mitigation": "The counterparty is deciding on incomplete information until consent clears.",
            "source": "story version",
        })

    updated = str(view.get("updated_at") or "")
    if updated:
        try:
            last = datetime.fromisoformat(updated.replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - last).days
            if age >= _STALE_AFTER_DAYS:
                risks.append({
                    "severity": "med" if age >= _STALE_AFTER_DAYS * 2 else "low",
                    "label": "Stalled",
                    "detail": f"No movement for {age} days.",
                    "mitigation": "Reopen the matter or close the deal; a stalled deal blocks its parties.",
                    "source": "deal",
                })
        except ValueError:
            pass

    return risks
