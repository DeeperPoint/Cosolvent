from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class SearchRequest(BaseModel):
    query: str | None = None
    filters: dict | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class SearchResult(BaseModel):
    id: str
    participant_type: str
    fields: dict
    score: float | None = None
    ai_profile: str | None = None


class SuggestedMatchSlot(BaseModel):
    score: float
    weight: float
    #: how a reachability slot scored, in words ("different region; the buyer collects")
    reason: str | None = None


class SuggestedMatchGate(BaseModel):
    name: str
    field: str
    passed: bool
    reason: str | None = None
    # GAP-14: set when a failing gate was made to pass by an escape hatch.
    unlocked: bool | None = None
    unlocked_by: dict | None = None
    # The reason the gate would have failed, before the hatch unlocked it.
    blocked_reason: str | None = None


class SuggestedMatchUnlockedGate(BaseModel):
    name: str
    rationale: str
    granting_authority: str | None = None
    edition: str | None = None


class SuggestedMatchModifier(BaseModel):
    applied: bool
    bonus: float


class MatchStoryRoute(BaseModel):
    gate: str | None = None
    would_have_blocked: str | None = None
    rationale: str = ""
    granting_authority: str | None = None
    edition: str | None = None
    # What the route still requires of the two sides (empty until routes record it).
    requires: list[str] = []


class MatchStory(BaseModel):
    """Deterministic plain-words "why this match" (discovery/match_story.py)."""
    headline: str
    points: list[str]
    route: MatchStoryRoute | None = None
    blocked: list[str] = []


class SuggestedMatchScoreBreakdown(BaseModel):
    vector: float
    vector_weight: float
    # Legacy field-overlap blend — present when no matching profile is configured.
    field_overlap: float | None = None
    field_overlap_weight: float | None = None
    # Config-driven weighted slots + hard gates (GAP-3) — present when a matching
    # profile is configured for the target type.
    slots: dict[str, SuggestedMatchSlot] | None = None
    gates: list[SuggestedMatchGate] | None = None
    # GAP-18c additive bonuses, per modifier name.
    modifiers: dict[str, SuggestedMatchModifier] | None = None


class SuggestedMatchResult(BaseModel):
    id: str
    participant_type: str
    score: float
    score_breakdown: SuggestedMatchScoreBreakdown
    fields: dict
    # Set on candidates excluded by a hard gate (returned in the response's `gated`
    # list so the "why gated out" reasons are visible).
    gated: bool | None = None
    gate_failures: list[str] | None = None
    # GAP-14: gates that would have excluded this candidate but were unlocked by an
    # escape hatch. Present on ranked results, not gated ones.
    unlocked_gates: list[SuggestedMatchUnlockedGate] | None = None
    # Present when a matching profile is configured for the target type.
    story: MatchStory | None = None


class SuggestedMatchesResponse(BaseModel):
    results: list[SuggestedMatchResult]
    total: int
    target_type: str
    # Candidates excluded by hard gates, ranked; only present when a matching
    # profile is configured.
    gated: list[SuggestedMatchResult] | None = None


class StandingInterestRequest(BaseModel):
    """A need to remember, so a counterpart arriving later still reaches this profile."""

    target_type: str | None = Field(
        default=None,
        description="Counterpart type to watch. Defaults to the first opposite-role type.",
    )
    criteria: dict | None = Field(
        default=None,
        description="Structured conditions: equality, a list of acceptable values, "
                    "or {'min': x, 'max': y} for a range.",
    )
    min_score: float = Field(
        default=0.0, ge=0.0, le=1.0,
        description="Composite score a candidate must reach before it is recorded at all.",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="When this need lapses — the availability window. Open-ended if unset.",
    )


class StandingInterest(BaseModel):
    id: str
    profile_id: str
    participant_type: str
    target_type: str
    criteria: dict
    min_score: float
    status: str
    expires_at: datetime | None = None
    last_swept_at: datetime | None = None
    created_at: datetime | None = None


class InterestMatch(BaseModel):
    id: str
    interest_id: str
    profile_id: str
    candidate_profile_id: str
    score: float
    score_breakdown: dict
    state: str
    scorer_version: str
    #: "arrival" or "sweep" — which path found it. The ratio says whether the
    #: safety net is still catching things the arrival path misses.
    matched_by: str
    matched_at: datetime | None = None


class MatchReportResponse(BaseModel):
    """One pair from both sides: ``forward`` as the viewer scores the candidate,
    ``inverse`` as the candidate's own matching would score the viewer."""
    forward: SuggestedMatchResult
    inverse: SuggestedMatchResult | None = None
