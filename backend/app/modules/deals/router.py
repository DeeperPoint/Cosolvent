"""Deal-assembly API — the Story Progression System (GAP-4/5/6).

Two participant primitives drive everything: respond (acknowledge/annotate/correct) and
consent (disclosure advance / audience expansion). The deal is a witnessed story-version
chain; milestones are the only exportable artifacts.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path

from app.core.config import settings
from app.core.dependencies import get_config, get_current_user, require_admin
from app.core.exceptions import ForbiddenError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.deals import service
from app.modules.deals.schemas import (
    ApproveOpeningRequest,
    ConsentRequest,
    CreateDealRequest,
    FacilitatorSearchRequest,
    FacilitatorSlotRequest,
    ReopenRequest,
    RespondRequest,
    SetInstrumentRequest,
)
from app.modules.reputation.schemas import RateDealRequest

router = APIRouter()


@router.post("")
async def create_deal(
    body: CreateDealRequest,
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.create_deal(user, body, config)


@router.get("")
async def list_deals(user: dict = Depends(get_current_user), config: MarketplaceConfig = Depends(get_config)):
    return await service.list_deals(user, config)


@router.post("/reminders/run")
async def run_reminders(
    _admin: dict = Depends(require_admin),
    config: MarketplaceConfig = Depends(get_config),
):
    """Manually trigger the acknowledgment-reminder sweep (also runs hourly via ARQ cron)."""
    return await service.run_reminder_sweep(config)


@router.get("/{deal_id}")
async def get_deal(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.get_deal(deal_id, user, config)


@router.get("/{deal_id}/risks")
async def deal_risks(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """What could stop this deal, derived from its current state."""
    return {"risks": await service.deal_risks(deal_id, user, config)}


@router.post("/{deal_id}/respond")
async def respond(
    body: RespondRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Acknowledge / annotate / correct the current story version (hash-pinned)."""
    return await service.respond(deal_id, user, body, config)


@router.post("/{deal_id}/opening/approve")
async def approve_opening(
    body: ApproveOpeningRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """The party the opening story is about approves it, minus any struck lines, before
    the other side sees it (story_progression.opening_review_by)."""
    return await service.approve_opening(deal_id, user, body.strike, config)


@router.post("/{deal_id}/advance")
async def advance(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Compose the next version from the current milestone + queued annotations."""
    return await service.advance(deal_id, user, config)


@router.post("/{deal_id}/consent")
async def consent(
    body: ConsentRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Authorize a disclosure: identity reveal (GAP-6) or audience expansion (GAP-7)."""
    return await service.consent(deal_id, user, body, config)


@router.post("/{deal_id}/instrument")
async def set_instrument(
    body: SetInstrumentRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.set_instrument(deal_id, user, body.instrument, config)


@router.post("/{deal_id}/facilitators")
async def set_facilitator(
    body: FacilitatorSlotRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.set_facilitator(deal_id, user, body, config)


@router.post("/{deal_id}/facilitators/search")
async def search_facilitators(
    body: FacilitatorSearchRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Ranked facilitator candidates of a role type, matched to this deal (GAP-7).
    With ``name`` in the body, match facilitators by company name instead."""
    return await service.facilitator_candidates(deal_id, user, body.role_type, config, name=body.name)


@router.post("/{deal_id}/reopen")
async def reopen(
    body: ReopenRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.reopen(deal_id, user, body.matter, config)


@router.post("/{deal_id}/versions/{version_id}/revive")
async def revive_version(
    deal_id: str = Path(...),
    version_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.revive_version(deal_id, version_id, user, config)


@router.get("/{deal_id}/brief")
async def get_brief(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.get_brief(deal_id, user, config)


@router.post("/{deal_id}/handoff")
async def handoff(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.handoff(deal_id, user, config)


@router.post("/{deal_id}/cancel")
async def cancel(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    return await service.cancel(deal_id, user, config)


@router.post("/{deal_id}/exit")
async def exit_deal(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Leave the deal (§7): drop from future acknowledgers; close the deal or reopen a slot."""
    return await service.exit_deal(deal_id, user, config)


@router.post("/{deal_id}/rate")
async def rate_deal(
    body: RateDealRequest,
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
):
    """Rate a counterparty on a deal that reached handoff (roadmap §9.2). Idempotent
    per (deal, rater, ratee) — resubmitting updates your existing rating."""
    from app.modules.reputation import service as reputation_service

    return await reputation_service.rate_deal(deal_id, user, body)


@router.post("/demo/open")
async def demo_open(
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Demo-only: open a deal with a synthetic counterparty from the other side of
    the market, because the anonymous showcase cache withholds the counterparty
    ids a caller would otherwise need. Disabled when DEMO_MODE=off."""
    if settings.demo_mode == "off":
        raise ForbiddenError("Demo actions are disabled (DEMO_MODE=off)")
    return await service.demo_open(user, config)


@router.post("/{deal_id}/demo/agree")
async def demo_agree(
    deal_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Demo-only: the other parties agree with the current state (acknowledge / admit /
    match disclosure) so one person can drive a deal solo. Disabled when DEMO_MODE=off."""
    if settings.demo_mode == "off":
        raise ForbiddenError("Demo actions are disabled (DEMO_MODE=off)")
    return await service.demo_agree(deal_id, user, config)
