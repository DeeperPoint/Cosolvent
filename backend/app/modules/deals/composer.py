"""Composition of story versions and rendering of the final Deal Brief.

The composer turns the deal's current snapshot + queued inputs into the next narrative.
It is disclosure-aware (GAP-6): at ``anonymous`` level it describes *capability, not
identity*; identities only appear once the deal has advanced to ``named``.

Composition has a deterministic core (so the engine works with no LLM and is testable)
and an optional LLM enhancement that is used when available and skipped on any failure.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("cosolvent.deals.composer")


def _type_word(party: dict[str, Any]) -> str:
    """The party's type in this market's words: ``type_label`` (set by the deals service
    from the participant type's name), else the slug made readable."""
    return str(party.get("type_label") or party.get("participant_type") or party.get("role")
               or "party").replace("_", " ")


def _party_descriptor(party: dict[str, Any], disclosure_level: str) -> str:
    """How a party is referred to at a given disclosure level."""
    ptype = _type_word(party)
    if disclosure_level == "anonymous":
        # Capability, not identity (GAP-6 anonymous-presentation rule).
        return f"a {ptype}"
    name = party.get("display_name")
    return f"{name} ({ptype})" if name else f"the {ptype}"


def _snapshot_lines(snapshot: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key, entry in (snapshot or {}).items():
        if isinstance(entry, dict):
            label = entry.get("label") or key
            value = entry.get("value")
            unit = f" {entry['unit']}" if entry.get("unit") else ""
        else:
            label, value, unit = key, entry, ""
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        lines.append(f"- **{label}:** {value}{unit}")
    return lines


def grade_evidence(snapshot: dict[str, Any], market_context: str = "") -> dict[str, Any]:
    """Grade composition inputs by evidence tier (§8 / evidence-relevance-tiers).

    * Tier A — deal-specific facts (the party-agreed snapshot). Anchors the case.
    * Tier B — confirmed market conditions (curated reference-library context).
    * Tier C — speculative signals. Deliberately EXCLUDED from version content.

    Withheld (redacted) snapshot entries are not evidence — they carry no value yet.
    """
    tier_a = [
        f"{(v.get('label') or k) if isinstance(v, dict) else k}: "
        f"{v.get('value') if isinstance(v, dict) else v}"
        f"{(' ' + v['unit']) if isinstance(v, dict) and v.get('unit') else ''}"
        for k, v in (snapshot or {}).items()
        if not (isinstance(v, dict) and (v.get("withheld") or v.get("value") in (None, "")))
    ]
    return {"tier_a": tier_a, "tier_b": (market_context or "").strip(), "tier_c_excluded": True}


def compose_narrative(
    deal: dict[str, Any],
    snapshot: dict[str, Any],
    disclosure_level: str,
    inputs: list[str],
    *,
    evidence: dict[str, Any] | None = None,
) -> str:
    """Deterministic Content-Match-Story draft for the current disclosure level.

    ``inputs`` are free-text carry-overs (annotations, corrections). ``evidence`` (if given)
    supplies graded Tier-A/Tier-B material for the value/skeptic sections; Tier C never enters.
    """
    parties = [p for p in deal.get("parties", []) if p.get("status") == "active"]
    who = "; ".join(_party_descriptor(p, disclosure_level) for p in parties) or "the parties"

    if disclosure_level == "anonymous":
        header = "A potential match has been identified."
    elif disclosure_level == "named":
        header = "The parties have revealed their identities and are exploring a deal."
    else:
        header = "The parties are assembling the deal."

    lines = [header, "", f"**Parties:** {who}.", ""]
    snap_lines = _snapshot_lines(snapshot)
    if snap_lines:
        lines.append("**Where things stand:**")
        lines.extend(snap_lines)
        lines.append("")
    ev = evidence or {}
    if ev.get("tier_b"):
        # Skeptic-addressed / evidence-weighted: ground the case in confirmed market context.
        lines.append("**Why this holds up (market context):**")
        lines.append(ev["tier_b"][:600])
        lines.append("")
    if inputs:
        lines.append("**Incorporated in this version:**")
        lines.extend(f"- {i}" for i in inputs if i)
    return "\n".join(lines).strip()


# The four travel properties (§8) the composer's prompt must satisfy. Forwarding-safety is
# additionally enforced mechanically by the consent engine (redaction) before publication.
_TRAVEL_TEST = (
    "The account must pass the 'travel test' — it will be forwarded to an approver who was "
    "never briefed:\n"
    "1) SELF-CONTAINED: legible cold, no prior context assumed.\n"
    "2) SKEPTIC-ADDRESSED: surface and answer the single most likely objection.\n"
    "3) EVIDENCE-WEIGHTED: rest claims on the provided deal facts (Tier A) and market context "
    "(Tier B) only; NEVER introduce speculation, predictions, or unstated signals (Tier C).\n"
    "4) FORWARDING-SAFE: reveal nothing beyond what is present; invent no facts."
)


async def enhance_narrative(base_narrative: str, disclosure_level: str) -> str:
    """Optionally polish the deterministic draft with the LLM, enforcing the travel test.
    Never fatal — falls back to the deterministic draft.
    """
    try:
        from app.modules.ai.llm_client import generate

        guard = (
            "Do NOT invent or infer participant identities, company names, or locations; "
            "describe capability only."
            if disclosure_level == "anonymous"
            else "You may use the identities already present; do not invent new facts."
        )
        out = await generate(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a neutral marketplace facilitator composing a short 'Content Match "
                        "Story' — an account of where a deal currently stands. Use only the information "
                        f"provided. {guard}\n\n{_TRAVEL_TEST}"
                    ),
                },
                {"role": "user", "content": f"Rewrite this into a tight, travel-safe narrative, preserving all facts:\n\n{base_narrative}"},
            ],
            use_case="match_story",
        )
        return out.strip() or base_narrative
    except Exception:
        logger.info("Story narrative LLM enhancement unavailable; using deterministic draft", exc_info=True)
        return base_narrative


def _route_lines(route: dict[str, Any] | None) -> list[str]:
    """The approved route the deal depends on, and what it still requires of the parties."""
    if not route:
        return []
    out = ["## Route", route.get("rationale") or "An approved route lets this pair through."]
    if route.get("would_have_blocked"):
        rule = route.get("rule") or f"the {str(route.get('gate') or 'matching').replace('_', ' ')} rule"
        out += ["", f"Without it, {rule} would have stopped this pair."]
    if route.get("granting_authority"):
        edition = f" ({route['edition']})" if route.get("edition") else ""
        out += ["", f"Authority: {route['granting_authority']}{edition}"]
    if route.get("requires"):
        out += ["", "**Still to do:**", *[f"- ☐ {r}" for r in route["requires"]]]
    return out + [""]


def _readable_date(value: Any) -> str:
    if hasattr(value, "strftime"):
        return f"{value.day} {value:%B %Y}"
    return str(value or "n/a")[:10]


def render_brief_markdown(
    deal: dict[str, Any],
    version: dict[str, Any],
    ref_block: str,
    provenance: list[dict[str, Any]],
    stage_labels: dict[str, str] | None = None,
) -> str:
    """Render the final milestone as the Deal Brief document (GAP-5).

    Includes a value-drivers section surfacing knowledge-pack content and a provenance
    header derived from the milestone chain (which comes free — the chain IS the provenance).
    """
    disclosure = version.get("disclosure_level", "deal_context")
    parties = [p for p in deal.get("parties", []) if p.get("status") == "active"]
    who = "\n".join(f"- {_party_descriptor(p, disclosure)}" for p in parties)
    stage_labels = stage_labels or {}

    deal_id = str(deal.get("_id") or deal.get("id") or "")
    created_str = _readable_date(deal.get("created_at"))

    lines = [
        "# Deal Brief",
        "",
        f"**Deal ID:** `{deal_id}`  ",
        # This renders during finalization, one step before `deal.status` flips to
        # brief_ready — state that outcome directly rather than the pre-transition value.
        "**Status:** Milestone reached — brief finalized  ",
        f"**Generated:** {created_str}",
        "",
        "> This is a non-binding summary for the parties' own use, not a contract.",
        "",
        "## Summary",
        version.get("narrative", ""),
        "",
        "## Parties",
        who or "- (none)",
        "",
        *_route_lines(deal.get("route")),
        "## Agreed Terms",
    ]
    # Parties and instrument have their own sections; repeating them as terms is noise.
    terms = {k: v for k, v in (version.get("snapshot") or {}).items() if k not in ("parties", "instrument")}
    snap_lines = _snapshot_lines(terms)
    lines.extend(snap_lines or ["- (none recorded)"])
    lines += ["", "## Instrument", f"- {(deal.get('instrument') or 'unspecified').replace('_', ' ')}"]

    slots = deal.get("facilitator_slots", [])
    lines += ["", "## Facilitators"]
    lines += [f"- {s.get('role_type')}: {s.get('status')}" for s in slots] or ["- (none required)"]

    if ref_block:
        lines += ["", "## Value Drivers (from the reference library)", ref_block]

    lines += ["", "## Provenance"]
    everyone = {p.get("user_id") for p in parties}
    names = {p.get("user_id"): _party_descriptor(p, disclosure) for p in parties}
    for m in provenance:
        acked = list(m.get("acknowledged_by", []))
        if acked and everyone <= set(acked):
            by = "both sides" if len(everyone) == 2 else "every party"
        else:
            by = ", ".join(names.get(a, "a former party") for a in acked) or "nobody yet"
        level = m.get("disclosure_level") or ""
        stage = stage_labels.get(level) or level.replace("_", " ")
        lines.append(f"- Version {m.get('seq')} ({stage}): acknowledged by {by}")
    scenario = deal.get("framework_scenario")
    if scenario and scenario != "no_framework":
        lines.append(f"- Framework: {scenario.replace('_', ' ')}")

    lines += [
        "",
        "## Next Steps",
        "- Confirm any remaining logistics, financing, or contracting details directly between the parties.",
        "- Retain this brief as the record of what was disclosed and agreed through the platform.",
        "- Reopen a specific matter from the deal page if new terms need to be captured after handoff.",
    ]
    return "\n".join(lines).strip()
