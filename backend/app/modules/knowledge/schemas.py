"""Pydantic models for reference-library domain Q&A and gap signals."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class AskRequest(BaseModel):
    query: str
    # Metadata pre-filter applied to reference_metadata (e.g. {"jurisdiction": "Canada"}).
    filters: dict | None = None
    vertical: str | None = None
    top_k: int = Field(default=8, ge=1, le=50)


class Citation(BaseModel):
    # The bracketed key the model cited, e.g. "27_2025".
    key: str
    source_doc_id: str | None = None
    # reference_library row ids backing this citation.
    chunk_ids: list[str] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)


class AskResponse(BaseModel):
    query: str
    # False when the reference library does not cover the question (a gap was logged).
    answered: bool
    answer: str
    citations: list[Citation] = Field(default_factory=list)
    # reference_library row ids supplied to the model as context (for transparency).
    used_chunks: list[str] = Field(default_factory=list)


class GapSignal(BaseModel):
    id: str
    query: str
    vertical: str | None = None
    filters: dict = Field(default_factory=dict)
    reason: str
    created_at: str | None = None


class GapSignalList(BaseModel):
    gaps: list[GapSignal]


# ── Escape hatches (GAP-14 conditional gates) ─────────────────────────────────

class EscapeHatchCondition(BaseModel):
    """Alternative-compliance predicate — same shape/semantics as a HardGate, plus
    two-sided forms: ``all`` (every sub-condition must pass), ``side="searcher"``
    (read ``field`` from the searching profile) and ``value_field`` (compare against
    the searcher's value of that field). See matching._condition_passes."""
    field: str | None = None
    op: str = Field(default="equals", pattern="^(equals|in|gte|lte|present|covers)$")
    value: object | None = None
    side: str = Field(default="candidate", pattern="^(candidate|searcher)$")
    value_field: str | None = None
    all: list[EscapeHatchCondition] | None = None

    @model_validator(mode="after")
    def _field_or_all(self) -> EscapeHatchCondition:
        if not self.all and not self.field:
            raise ValueError("an escape-hatch condition needs `field` or a non-empty `all`")
        return self


class EscapeHatchCreate(BaseModel):
    # The hard gate this hatch conditions (HardGate.name from the matching config).
    gate_name: str
    condition: EscapeHatchCondition
    rationale: str = ""
    vertical: str | None = None
    # Optional link back to the pull signal that motivated this hatch.
    source_gap_id: str | None = None
    # Structured provenance (MarketForge "alternative routes" design): the body +
    # clause that actually grants the route, e.g. "UL 9540A Ed. 4 §8.3". A curator
    # may still save a hatch without one (a draft, pending research), but the
    # matching engine will not let it unlock a gate until this is set — "a route
    # the platform inferred is not a route."
    granting_authority: str | None = None
    # What the route is versioned against (an edition, not a calendar date) — a
    # provision valid under one edition may not survive the next.
    edition: str | None = None
    evidence_status: str = Field(default="unconfirmed", pattern="^(confirmed|unconfirmed|refuted)$")
    # What the route still requires of the two sides once it lets a pair through (e.g.
    # "file the equivalence certificate"). Carried onto the deal and listed in its brief.
    requires: list[str] | None = None


class EscapeHatchEvidenceUpdate(BaseModel):
    evidence_status: str = Field(pattern="^(confirmed|unconfirmed|refuted)$")
    granting_authority: str | None = None


class EscapeHatchPreview(BaseModel):
    """A route not yet saved: how many blocked candidates would it unlock?"""
    gate_name: str
    condition: EscapeHatchCondition


class EscapeHatch(BaseModel):
    id: str
    gate_name: str
    condition: dict
    rationale: str
    vertical: str | None = None
    status: str
    granting_authority: str | None = None
    edition: str | None = None
    evidence_status: str = "unconfirmed"
    metadata: dict = Field(default_factory=dict)
    created_at: str | None = None
