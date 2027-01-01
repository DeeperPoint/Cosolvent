from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Request
from app.core import rate_limit
from app.core.demo_policy import refuse_in_demo
from app.core.dependencies import get_config, get_current_user, get_optional_user, require_admin
from app.core.exceptions import AppError, ForbiddenError, TooManyRequestsError, UnauthorizedError
from app.modules.auth import audit
from app.core.marketplace_config import MarketplaceConfig
from app.modules.auth.signup_policy import public_application_allowed
from app.modules.discovery import interests as discovery_interests
from app.modules.discovery import matching as discovery_matching
from app.modules.discovery.schemas import (
    InterestMatch,
    MatchReportResponse,
    StandingInterest,
    StandingInterestRequest,
    SuggestedMatchesResponse,
)
from app.modules.profiles import service
from app.modules.profiles.register_helpers import ensure_role_matches_route
from app.modules.profiles.register_request import parse_anonymous_register, parse_authenticated_register_body
from app.modules.profiles.schemas import AIProfileActionResponse, DraftUpdateRequest, PrivacyUpdate, SharingUpdate

router = APIRouter()


def _validate_type(type_slug: str, config: MarketplaceConfig) -> str:
    if config.get_type(type_slug) is None:
        from fastapi import HTTPException
        raise HTTPException(404, f"Unknown participant type: {type_slug}")
    return type_slug


@router.post("/{type_slug}/register")
async def register(
    request: Request,
    type_slug: str = Path(...),
    user: dict | None = Depends(get_optional_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    if user is not None:
        ct = (request.headers.get("content-type") or "").lower()
        if "multipart/form-data" in ct:
            raise AppError("Use application/json when authenticated", status_code=415)
        fields_payload = await parse_authenticated_register_body(request)
        ensure_role_matches_route(user, type_slug)
        return await service.register(user, config, fields_payload)

    email, fields_payload, file_parts = await parse_anonymous_register(request)
    if not email:
        raise UnauthorizedError("email is required when no session is present")
    if not public_application_allowed(config):
        raise ForbiddenError("Public application submission is disabled")
    return await service.submit_application_without_account(
        email,
        type_slug,
        config,
        fields_payload,
        file_parts=file_parts or None,
    )


# Anonymous, unauthenticated: called from the public registration form before an
# account exists. It runs an LLM call, so it carries its own per-IP throttle.
_EXTRACT_IP_LIMIT = 40
_EXTRACT_IP_WINDOW_SECONDS = 3600
_EXTRACT_MAX_CHARS = 6000


@router.post("/{type_slug}/register/extract")
async def register_extract(
    body: dict,
    request: Request,
    type_slug: str = Path(...),
    config: MarketplaceConfig = Depends(get_config),
):
    """AI-assisted registration: prose (typed, pasted, or dictated) -> pre-filled form
    fields. Stateless — nothing is saved; the applicant edits the form and submits it
    through POST /{type_slug}/register as usual."""
    refuse_in_demo("a description in your own words")
    _validate_type(type_slug, config)

    ip = audit.client_ip(request)
    if ip:
        count = await rate_limit.hit(f"register_extract:ip:{ip}", _EXTRACT_IP_WINDOW_SECONDS)
        if count > _EXTRACT_IP_LIMIT:
            raise TooManyRequestsError(
                "Too many AI-assist requests. Try again later or fill the form manually.",
                retry_after=_EXTRACT_IP_WINDOW_SECONDS,
            )

    text = str(body.get("text") or "").strip()
    if len(text) < 10:
        raise AppError("Write a sentence or two about your business first", status_code=422)
    if len(text) > _EXTRACT_MAX_CHARS:
        raise AppError(
            f"That description is too long — keep it under {_EXTRACT_MAX_CHARS} characters.",
            status_code=422,
        )
    return await service.extract_for_registration(type_slug, text, config)


@router.get("/{type_slug}/draft")
async def get_draft(
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.get_draft(user)


@router.put("/{type_slug}/draft")
async def update_draft(
    body: DraftUpdateRequest,
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.update_draft(user, body.fields, config)


@router.post("/{type_slug}/draft/submit")
async def submit_draft(
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.submit_draft(user, config)


@router.get("/{type_slug}/me")
async def get_my_profile(
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.get_my_profile(user, config)


@router.post("/{type_slug}/me/extract")
async def extract_from_prose(
    body: dict,
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """GAP-11: describe yourself in prose -> canonical fields are extracted and applied."""
    refuse_in_demo("a description in your own words", user)
    _validate_type(type_slug, config)
    text = str(body.get("text") or "").strip()
    if len(text) < 10:
        raise AppError("Write a sentence or two about your business first", status_code=422)
    return await service.extract_from_prose(user, text, config)


@router.get("/{type_slug}/me/clarify")
async def get_clarification(
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Loop-1: the next clarifying question for the caller's own profile."""
    _validate_type(type_slug, config)
    return await service.next_clarification(user, config)


@router.post("/{type_slug}/me/clarify")
async def answer_clarification(
    body: dict,
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Loop-1: answer a clarifying question -> field fills -> completeness jumps."""
    _validate_type(type_slug, config)
    field = body.get("field")
    if not field:
        raise AppError("field is required", status_code=422)
    return await service.answer_clarification(user, field, body.get("value"), config)


@router.get("/{type_slug}/me/privacy")
async def get_my_privacy(
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """The caller's own hiding settings (``privacy.hiding``; profiles/privacy.py)."""
    from app.modules.profiles import privacy
    from app.modules.profiles.repository import get_profile_by_user

    _validate_type(type_slug, config)
    rule = privacy.rule_for(config, user.get("participant_type"))
    settings = privacy.of(await get_profile_by_user(str(user["_id"])))
    return {**await privacy.describe(config, settings),
            "can_hide": rule is not None,
            "can_hide_from_browse": bool(rule and rule.browse),
            "hide_from_types": rule.from_types if rule else []}


@router.put("/{type_slug}/me/privacy")
async def update_my_privacy(
    body: PrivacyUpdate,
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Hide from browse and search, or from a named profile (``hide``), or undo it (``unhide``)."""
    from app.modules.profiles import privacy

    _validate_type(type_slug, config)
    return await privacy.update(config, user, hidden_from_browse=body.hidden_from_browse,
                                hide=body.hide, unhide=body.unhide)


@router.put("/{type_slug}/me/sharing")
async def update_my_sharing(
    body: SharingUpdate,
    type_slug: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Choose which of your protected fields a counterparty sees once you have both opted in
    (engine/visibility_engine.py). Contact fields are shown then anyway; private ones never."""
    _validate_type(type_slug, config)
    ensure_role_matches_route(user, type_slug)
    return await service.update_sharing(user, type_slug, config, body.on_opt_in)


@router.post("/{type_slug}/{profile_id}/interest")
async def signal_interest(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Tell this profile's owner you're interested, without writing first or being named
    (``privacy.interest``). Once per profile."""
    from app.modules.profiles import privacy

    _validate_type(type_slug, config)
    return await privacy.signal_interest(config, user, profile_id)


@router.get("/{type_slug}/{profile_id}/interest")
async def interest_status(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Whether the caller already signalled interest in this profile, or hid from it."""
    from app.modules.profiles import privacy
    from app.modules.profiles.repository import get_profile_by_user

    _validate_type(type_slug, config)
    me = await get_profile_by_user(str(user["_id"]))
    return {"sent": privacy.interest_sent(me, profile_id),
            "hidden": profile_id in privacy.of(me)["hidden_from"]}


@router.get("/{type_slug}/{profile_id}")
async def get_profile(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    user: dict | None = Depends(get_optional_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.get_profile(profile_id, type_slug, config, user)


@router.put("/{type_slug}/{profile_id}")
async def update_profile(
    body: DraftUpdateRequest,
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.update_profile(profile_id, user, body.fields, config)


@router.post("/{type_slug}/{profile_id}/ai-generate", response_model=AIProfileActionResponse)
async def ai_generate(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await service.ai_generate_profile(profile_id, user, config)


@router.post("/{type_slug}/{profile_id}/ai-approve", response_model=AIProfileActionResponse)
async def ai_approve(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    _admin: dict = Depends(require_admin),
):
    return await service.ai_approve_profile(profile_id)


@router.post("/{type_slug}/{profile_id}/ai-reject", response_model=AIProfileActionResponse)
async def ai_reject(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    _admin: dict = Depends(require_admin),
):
    return await service.ai_reject_profile(profile_id)


@router.get(
    "/{type_slug}/{profile_id}/suggested-matches",
    response_model=SuggestedMatchesResponse,
)
async def suggested_matches(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    target_type: str | None = Query(None, description="Counterpart participant type to score against. Defaults to the first opposite-role type."),
    limit: int = Query(20, ge=1, le=100),
    min_score: float = Query(0.0, ge=0.0, le=1.0, description="Minimum cosine similarity (pre-composite) for a candidate to be considered."),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await discovery_matching.suggested_matches(
        config,
        profile_id=profile_id,
        type_slug=type_slug,
        viewer=user,
        target_type=target_type,
        limit=limit,
        min_score=min_score,
    )


@router.get(
    "/{type_slug}/{profile_id}/match-report/{candidate_id}",
    response_model=MatchReportResponse,
)
async def match_report(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    candidate_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """One pair from both sides: the candidate as you score it, and you as the
    candidate's own matching would score you. Owner or admin only."""
    _validate_type(type_slug, config)
    return await discovery_matching.match_report(
        config, profile_id=profile_id, type_slug=type_slug, viewer=user, candidate_id=candidate_id,
    )


@router.post(
    "/{type_slug}/{profile_id}/standing-interests",
    response_model=StandingInterest,
    status_code=201,
)
async def create_standing_interest(
    body: StandingInterestRequest,
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Remember this need so a counterpart arriving later is matched to it.

    ``suggested-matches`` answers "who matches me now" and forgets the question.
    This records it, so the engine can answer it again when the market changes.
    Owner or admin only.
    """
    _validate_type(type_slug, config)
    return await discovery_interests.create_interest(
        config,
        profile_id=profile_id,
        type_slug=type_slug,
        viewer=user,
        target_type=body.target_type,
        criteria=body.criteria,
        min_score=body.min_score,
        expires_at=body.expires_at,
    )


@router.get(
    "/{type_slug}/{profile_id}/standing-interests",
    response_model=list[StandingInterest],
)
async def list_standing_interests(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    status: str | None = Query("active", description="Filter by status; omit for all."),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    _validate_type(type_slug, config)
    return await discovery_interests.list_interests(
        profile_id=profile_id, viewer=user, status=status,
    )


@router.delete("/{type_slug}/{profile_id}/standing-interests/{interest_id}", status_code=204)
async def cancel_standing_interest(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    interest_id: str = Path(...),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Stop watching. The row is kept as cancelled rather than deleted, so the
    matches already found for it stay readable."""
    _validate_type(type_slug, config)
    await discovery_interests.cancel_interest(interest_id=interest_id, viewer=user)
    return None


@router.get(
    "/{type_slug}/{profile_id}/standing-interest-matches",
    response_model=list[InterestMatch],
)
async def list_interest_matches(
    type_slug: str = Path(...),
    profile_id: str = Path(...),
    state: list[str] | None = Query(None, description="Filter by state: new, notified, seen, dismissed, stale."),
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user),
    config: MarketplaceConfig = Depends(get_config),
):
    """Matches found for this profile's standing interests, newest first."""
    _validate_type(type_slug, config)
    return await discovery_interests.list_matches(
        profile_id=profile_id, viewer=user, states=state, limit=limit,
    )
