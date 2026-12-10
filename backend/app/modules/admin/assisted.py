"""Assisted profiles: staff build a participant's profile with them, side by side, for people
who can't (or would rather not) do onboarding alone at a keyboard.

  - Staff fill the same form as the participant would, in their presence, and must confirm the
    participant agreed to what is shared and with whom. The profile goes live at once (staff are
    the approvers) and records who helped build it.
  - Production: the participant gets an account under their email and a one-time claim code;
    they set their own password with it (``POST /api/auth/claim``). Staff never learn the
    password. The code is stored hashed, expires after ``CLAIM_DAYS``, works once, and is
    voided after ``MAX_CLAIM_FAILURES`` wrong tries.
  - Demo: no real person may be entered, so the profile is saved as a synthetic practice
    profile (no account to claim).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError

from app.core.demo_policy import is_demo
from app.core.exceptions import AppError, ConflictError
from app.core.marketplace_config import MarketplaceConfig

logger = logging.getLogger("cosolvent")

CLAIM_DAYS = 14
MAX_CLAIM_FAILURES = 5
MIN_PASSWORD_LENGTH = 8

CLAIM_REFUSED = "That code doesn't match, or it has expired. Ask the staff who helped you for a new one."


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def _new_claim_code() -> str:
    """Twelve hex characters in three groups ("A1B2-C3D4-E5F6"): easy to read out or write down."""
    return "-".join(secrets.token_hex(2).upper() for _ in range(3))


def _expired(value: Any) -> bool:
    if not value:
        return True
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when < datetime.now(timezone.utc)


async def create_assisted_profile(
    config: MarketplaceConfig,
    staff: dict,
    participant_type: str,
    fields: dict[str, Any],
    consent: bool,
    email: str | None,
) -> dict[str, Any]:
    from app.core.database import get_collection
    from app.engine.schema_engine import compute_completeness, validate_profile_fields
    from app.modules.activity import service as activity
    from app.modules.auth import repository as auth_repo
    from app.modules.population import repository as pop_repo
    from app.modules.profiles import repository as profiles_repo
    from app.modules.profiles.service import _queue_profile_index

    schema = config.profile_schemas.get(participant_type)
    if not config.get_type(participant_type) or schema is None:
        raise AppError(f"Unknown participant type '{participant_type}'.", status_code=422)
    if not consent:
        raise AppError(
            "Confirm that the participant agreed to what is shared, and with whom, before saving.",
            status_code=422,
        )
    try:
        validated = validate_profile_fields(config, participant_type, fields)
    except ValidationError as exc:
        labels = {f.name: f.label for f in schema.all_fields}
        names = sorted({labels.get(str(e["loc"][0]), str(e["loc"][0])) for e in exc.errors() if e.get("loc")})
        raise AppError("Please fill in or fix: " + ", ".join(names) + ".", status_code=422) from exc
    completeness = compute_completeness(config, participant_type, validated)
    now = datetime.now(timezone.utc)
    stamp = {"assisted_by": str(staff["_id"]), "assisted_at": now.isoformat()}

    claim: str | None = None
    if is_demo():
        ext = f"assisted-{uuid.uuid4().hex[:8]}"
        profile, _ = await pop_repo.upsert_synthetic_profile(
            ext, participant_type, validated, completeness, email=f"{ext}@practice.local"
        )
        await profiles_repo.update_profile(str(profile["_id"]), {**stamp, "practice": True})
    else:
        email = (email or "").strip().lower()
        if "@" not in email:
            raise AppError("Enter the participant's email: it is how they claim the account.", status_code=422)
        if await auth_repo.find_user_by_email(email):
            raise ConflictError("That email already has an account.")
        user = await auth_repo.create_user(email=email, password_hash=None, participant_type=participant_type)
        await get_collection("users").update_one({"_id": str(user["_id"])}, {"$set": {"has_onboarded": True}})
        claim = await _set_claim(str(user["_id"]), now)
        profile = await profiles_repo.create_profile(
            user_id=str(user["_id"]),
            participant_type=participant_type,
            fields=validated,
            status="active",
            completeness=completeness,
        )
        await profiles_repo.update_profile(str(profile["_id"]), dict(stamp))

    try:
        await _queue_profile_index(str(profile["_id"]))
    except Exception:  # matching picks it up at the next re-index; the profile itself is saved
        logger.warning("Could not queue indexing for assisted profile %s", profile["_id"], exc_info=True)
    try:
        await activity.record(
            "profile.assisted",
            subject_type="profile",
            subject_id=str(profile["_id"]),
            actor_id=str(staff["_id"]),
            detail="Built with a participant by staff",
            metadata={"participant_type": participant_type, "practice": claim is None},
        )
    except Exception:
        logger.warning("Could not record activity for assisted profile %s", profile["_id"], exc_info=True)

    return {
        "profile_id": str(profile["_id"]),
        "participant_type": participant_type,
        "practice": claim is None,
        "claim_code": claim,
        "claim_expires_days": CLAIM_DAYS if claim else None,
    }


async def _set_claim(user_id: str, now: datetime) -> str:
    from app.core.database import get_collection

    claim = _new_claim_code()
    await get_collection("users").update_one({"_id": user_id}, {"$set": {
        "claim_code_hash": _hash_code(claim),
        "claim_expires_at": (now + timedelta(days=CLAIM_DAYS)).isoformat(),
        "claim_failures": 0,
    }})
    return claim


async def reissue_claim_code(user_id: str) -> dict[str, Any]:
    """A new code for an account staff created that nobody has claimed yet: the code expired,
    was voided after wrong tries, or was lost. The previous code stops working."""
    from app.core.exceptions import ForbiddenError, NotFoundError
    from app.modules.admin import repository as admin_repo
    from app.modules.auth import repository as auth_repo

    if is_demo():
        raise ForbiddenError("There are no real accounts to claim in a demo.")
    user = await admin_repo.get_user(user_id)
    if not user:
        raise NotFoundError("User not found")
    full = await auth_repo.find_user_by_email(user["email"])
    if (full or {}).get("password_hash"):
        raise ConflictError("This account has already been claimed; the person can reset their password instead.")
    if user.get("is_active") is False:
        raise ConflictError("This account is deactivated; activate it first.")
    claim = await _set_claim(str(user["_id"]), datetime.now(timezone.utc))
    return {"user_id": str(user["_id"]), "claim_code": claim, "claim_expires_days": CLAIM_DAYS}


async def claim_account(email: str, code: str, password: str) -> dict:
    """The participant sets their own password with the code staff gave them (production only).

    The same vague refusal covers an unknown email, a wrong code, a used code and an expired
    one, so the endpoint can't be used to find out which emails have a pending claim."""
    from app.core.database import get_collection
    from app.core.security import hash_password
    from app.modules.auth import repository as auth_repo

    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise AppError(f"Choose a password of at least {MIN_PASSWORD_LENGTH} characters.", status_code=422)
    user = await auth_repo.find_user_by_email((email or "").strip().lower())
    stored = (user or {}).get("claim_code_hash")
    if not user or not stored or user.get("is_active") is False or _expired(user.get("claim_expires_at")):
        raise AppError(CLAIM_REFUSED, status_code=400)

    users = get_collection("users")
    if not hmac.compare_digest(stored, _hash_code(code or "")):
        failures = int(user.get("claim_failures") or 0) + 1
        update: dict[str, Any] = {"claim_failures": failures}
        if failures >= MAX_CLAIM_FAILURES:  # void the code; staff issue a new one
            update.update({"claim_code_hash": None, "claim_expires_at": None})
        await users.update_one({"_id": str(user["_id"])}, {"$set": update})
        raise AppError(CLAIM_REFUSED, status_code=400)

    # The proxy applies only $set, so the code is cleared by setting it to None: single use.
    await users.update_one({"_id": str(user["_id"])}, {"$set": {
        "password_hash": hash_password(password),
        "claim_code_hash": None,
        "claim_expires_at": None,
        "claim_failures": 0,
    }})
    return user
