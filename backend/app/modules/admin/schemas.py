from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ApprovalAction(BaseModel):
    feedback: str | None = None


class ApplicationDecisionResponse(BaseModel):
    status: Literal["approved", "rejected"]
    profile_id: str | None = None
    feedback: str | None = None


class UserRoleUpdate(BaseModel):
    role: Literal["user", "admin"]


class UserStatusUpdate(BaseModel):
    is_active: bool


class ProfileStatusUpdate(BaseModel):
    status: Literal["active", "suspended", "pending"]


class FAQCreate(BaseModel):
    question: str
    answer: str
    category: str | None = None
    sort_order: int = 0


class FAQUpdate(BaseModel):
    question: str | None = None
    answer: str | None = None
    category: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class AssistedProfileCreate(BaseModel):
    """Staff building a profile with the participant present."""

    participant_type: str
    fields: dict[str, Any] = Field(default_factory=dict)
    #: staff confirm the participant agreed to what is shared, and with whom
    consent: bool = False
    #: production only: the account the participant will claim; ignored in a demo
    email: str | None = None
