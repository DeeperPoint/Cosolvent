"""Demo or production: never both.

A **demo** deployment (``DEMO_MODE`` = ``showcase``, ``live`` or ``full``) runs on synthetic
people only. A visitor steps in as one of them (``POST /api/auth/demo-persona``); nobody can
create a real account, and nothing that invites a visitor to type or upload real information
about themselves is open: self-service sign-up, anonymous applications, the "in your own
words" AI intake, and file uploads. Only watermarked (synthetic) populations can be loaded.

A **production** deployment (``DEMO_MODE=off``) is the reverse: real people only, and
watermarked synthetic records are refused at import.

Admins are staff, not participants, so they keep their own login and uploads in both.
"""

from __future__ import annotations

from typing import Literal

from app.core.config import settings
from app.core.exceptions import ForbiddenError

PopulationMode = Literal["demo", "production"]

NO_REAL_ACCOUNTS = (
    "This is a demo with synthetic people only, so it can't hold a real account. "
    "Step in as one of the synthetic participants instead."
)
NO_REAL_INFORMATION = (
    "This is a demo with synthetic people only, so it doesn't accept {what}. "
    "Please don't enter real information about yourself or anyone else."
)


def is_demo() -> bool:
    """True for every demo mode; only ``off`` is production."""
    return settings.demo_mode != "off"


def _is_staff(user: dict | None) -> bool:
    return bool(user) and (user or {}).get("role") == "admin"


def refuse_real_accounts() -> None:
    """Raise in a demo deployment, where no real account can be created or claimed."""
    if is_demo():
        raise ForbiddenError(NO_REAL_ACCOUNTS)


def refuse_in_demo(what: str, user: dict | None = None) -> None:
    """Raise when a participant (or an anonymous caller) tries to put real information
    into a demo deployment. ``what`` names it for the message, e.g. "uploaded files"."""
    if is_demo() and not _is_staff(user):
        raise ForbiddenError(NO_REAL_INFORMATION.format(what=what))


def population_mode() -> PopulationMode:
    """The only population mode this deployment loads."""
    return "demo" if is_demo() else "production"


def population_mode_allowed(mode: str) -> bool:
    """A demo deployment loads only watermarked records; production only real ones."""
    return mode == population_mode()


def capabilities() -> dict[str, bool]:
    """What a frontend needs to show the right banner and hide closed doors."""
    demo = is_demo()
    return {
        "synthetic_only": demo,
        "real_accounts": not demo,
        "participant_uploads": not demo,
        "own_words_intake": not demo,
        "persona_sign_in": demo,
    }
