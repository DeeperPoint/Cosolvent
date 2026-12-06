"""What to call a participant once identities are revealed, without inventing anything.

A label is the value of the field ``story_progression.party_label_fields`` names for the
participant's type (else the type's own name) plus a short, stable reference, e.g.
"Organic grower PR-012" or "Buyer BU-3F9A21". The reference lets two parties with the same
description be told apart; it is derived from the record, never made up.
"""

from __future__ import annotations

from typing import Any

from app.core.marketplace_config import MarketplaceConfig


def type_name(config: MarketplaceConfig, slug: str) -> str:
    """The participant type's display name, lower case ("buyer"); the slug if unknown."""
    pt = config.get_type(slug) if slug else None
    return (pt.name if pt else (slug or "party").replace("_", " ")).lower()


def short_ref(profile: dict[str, Any]) -> str:
    """A stable, non-identifying handle: a two-letter type prefix and the trailing number of
    the record's external id ("PR-012"), else the start of the profile id ("PR-3F9A21")."""
    prefix = (str(profile.get("participant_type") or "xx")[:2]).upper()
    ext = str(profile.get("external_id") or "")
    digits = ext.rsplit("-", 1)[-1] if "-" in ext else ""
    if digits.isdigit():
        return f"{prefix}-{digits}"
    return f"{prefix}-{str(profile.get('_id') or profile.get('id') or '')[:6].upper()}"


def party_label(config: MarketplaceConfig, profile: dict[str, Any]) -> str:
    """The configured field's value (first item of a list) or the type name, plus short_ref."""
    ptype = str(profile.get("participant_type") or "")
    field = config.story_progression.party_label_fields.get(ptype)
    value = (profile.get("fields") or {}).get(field) if field else None
    if isinstance(value, list):
        value = value[0] if value else None
    word = str(value).replace("_", " ").strip() if value not in (None, "") else type_name(config, ptype)
    return f"{word[:1].upper()}{word[1:]} {short_ref(profile)}"
