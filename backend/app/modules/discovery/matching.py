"""Profile-to-profile suggested matches.

Given an owner's active profile, this service ranks counterpart-type profiles by
combining semantic similarity (pgvector cosine on stored embeddings) with
structured field overlap on the marketplace's configured ``discovery.filter_fields``.

This is not the same surface as ``/api/search``:

- The viewer must be the profile owner or an admin — never anonymous.
- Matching ignores ``visible_in_search``; that flag governs the public catalog.
  Suggested matches are private recommendations whose follow-through still flows
  through the existing ``communication.conversation_rules``.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.core.exceptions import AppError, ForbiddenError, NotFoundError, ServiceUnavailableError
from app.core.marketplace_config import MarketplaceConfig
from app.engine.visibility_engine import Viewer, relations_to, visible_fields
from app.modules.files.picture import attach_pictures
from app.modules.discovery import vector_service
from app.modules.discovery.match_story import build_match_story
from app.modules.knowledge import active_escape_hatches, maybe_record_gate_gap
from app.modules.profiles import repository as profiles_repo

# Composite score weights. Sum to 1.0; tunable per marketplace later (see Cosolvent-ROADMAP.md §4.2).
VECTOR_WEIGHT = 0.7
FIELD_OVERLAP_WEIGHT = 0.3

MAX_LIMIT = 100


async def suggested_matches(
    config: MarketplaceConfig,
    *,
    profile_id: str,
    type_slug: str,
    viewer: dict[str, Any],
    target_type: str | None = None,
    limit: int = 20,
    min_score: float = 0.0,
) -> dict[str, Any]:
    """Return ranked counterpart-type profiles for ``profile_id``.

    Authorization: requires the viewer to own ``profile_id`` or to be an admin.
    Returns at most ``min(limit, MAX_LIMIT)`` candidates, with ``score`` already
    composited from vector similarity and field overlap.
    """
    profile = await profiles_repo.get_profile_by_id(profile_id)
    if not profile or profile.get("participant_type") != type_slug:
        raise NotFoundError("Profile not found")
    if profile.get("status") != "active":
        raise AppError("Suggested matches require an active profile", status_code=409)

    is_owner = str(viewer.get("_id", "")) == str(profile.get("user_id", ""))
    is_admin = viewer.get("role") == "admin"
    if not (is_owner or is_admin):
        raise ForbiddenError("Suggested matches are visible to the profile owner only")

    resolved_target = _resolve_target_type(config, type_slug, target_type)

    if not config.discovery.ai.vector_search_enabled:
        raise ServiceUnavailableError(
            "Suggested matches require vector search; enable discovery.ai.vector_search_enabled"
        )

    embedding = await vector_service.get_profile_embedding(profile_id)
    if embedding is None:
        # Profile exists and is active but the indexer hasn't run yet.
        raise AppError(
            "Profile is not indexed yet; matches will become available after background indexing completes",
            status_code=409,
        )

    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    candidates = await vector_service.find_similar_profiles(
        embedding=embedding,
        participant_types=[resolved_target],
        exclude_profile_ids=[profile_id],
        min_score=max(0.0, float(min_score)),
        limit=safe_limit,
    )

    self_fields = profile.get("fields", {}) or {}

    # What the person asking may read of each candidate (visible_fields): an admin sees every
    # field; the owner sees a candidate's public fields, and more only once the two have opted
    # in to each other. Scoring and gates below still read the whole record.
    relations = await relations_to(
        Viewer.of(viewer),
        [str((c.get("profile") or {}).get("user_id") or "") for c in candidates],
        config,
    )

    # When the marketplace declares a matching profile for this target, use the
    # config-driven weighted-slot + hard-gate model; otherwise fall back to the
    # legacy semantic + field-overlap blend (keeps existing configs working).
    match_profile = config.discovery.matching.profile_for(resolved_target)

    # GAP-14 (payoff half): active escape hatches make the profile's hard gates
    # conditional. Fetched once per request; grouped by the gate they condition.
    hatches_by_gate: dict[str, list[dict[str, Any]]] = {}
    if match_profile is not None and match_profile.hard_gates:
        hatches_by_gate = await active_escape_hatches()

    results: list[dict[str, Any]] = []
    gated: list[dict[str, Any]] = []
    blocked_gates: dict[str, str] = {}  # gate_name -> reason, for the Loop-2 pull signal
    from app.modules.profiles.privacy import hides_from

    for cand in candidates:
        cand_profile = cand.get("profile", {}) or {}
        cand_fields = cand_profile.get("fields", {}) or {}
        vector_score = float(cand.get("score", 0.0))

        # A candidate who hid from this profile by name (privacy.hiding) is left out entirely,
        # as if never indexed. An admin looking at someone's matches still sees everyone.
        if not is_admin and hides_from(cand_profile, profile_id):
            continue

        # GAP-18b: the symmetric blocker screen runs before anything else. A candidate
        # it excludes is dropped silently -- not added to `results` or `gated` -- so it
        # is indistinguishable, on either side, from a candidate the vector search never
        # surfaced. See BlockerRule's docstring for why that symmetry is the point.
        if match_profile is not None and _blocked_by_screen(
            self_fields, cand_fields, match_profile.blocker_screen
        ):
            continue

        filtered_fields = visible_fields(
            config,
            {**cand_profile, "participant_type": resolved_target},
            relations.get(str(cand_profile.get("user_id") or ""), "other"),
        )
        entry: dict[str, Any] = {
            "id": cand["id"],
            "participant_type": resolved_target,
            "fields": filtered_fields,
        }

        if match_profile is None:
            overlap = _compute_field_overlap(config.discovery.filter_fields, self_fields, cand_fields)
            composite = VECTOR_WEIGHT * vector_score + FIELD_OVERLAP_WEIGHT * overlap
            entry["score"] = round(composite, 6)
            entry["score_breakdown"] = {
                "vector": round(vector_score, 6),
                "field_overlap": round(overlap, 6),
                "vector_weight": VECTOR_WEIGHT,
                "field_overlap_weight": FIELD_OVERLAP_WEIGHT,
            }
            results.append(entry)
            continue

        # Config-driven scoring: composite = vector_weight·vector + Σ slot.weight·slot_score.
        composite = match_profile.vector_weight * vector_score
        slot_detail: dict[str, Any] = {}
        for slot in match_profile.slots:
            if slot.comparator == "reachability":
                s, how = reach_score(slot, self_fields, cand_fields)
                slot_detail[slot.name] = {"score": round(s, 6), "weight": slot.weight, "reason": how}
            else:
                s = _slot_score(slot.comparator, self_fields, cand_fields, slot.fields)
                slot_detail[slot.name] = {"score": round(s, 6), "weight": slot.weight}
            composite += slot.weight * s

        # GAP-18c: modifiers add on top of the weighted budget -- never subtract, so
        # a candidate with no evidence scores exactly as if the modifier didn't exist,
        # never worse. Clamp the composite afterward since it can now exceed 1.0.
        modifier_detail: dict[str, Any] = {}
        for modifier in match_profile.modifiers:
            applied = cand_fields.get(modifier.field) not in (None, "", [], False)
            bonus = modifier.max_bonus if applied else 0.0
            composite += bonus
            modifier_detail[modifier.name] = {"applied": applied, "bonus": bonus}
        composite = min(composite, 1.0)

        gate_results = _evaluate_gates(
            cand_fields, match_profile.hard_gates, hatches_by_gate, self_fields
        )
        entry["score"] = round(composite, 6)
        entry["score_breakdown"] = {
            "vector": round(vector_score, 6),
            "vector_weight": match_profile.vector_weight,
            "slots": slot_detail,
            "modifiers": modifier_detail,
            "gates": gate_results,
        }

        unlocked = [g for g in gate_results if g.get("unlocked")]
        if unlocked:
            # The "Match is unlocked!" moment: a gate that would have excluded this
            # candidate was satisfied by an escape hatch's alternative-compliance path.
            entry["unlocked_gates"] = [
                {
                    "name": g["name"],
                    "rationale": g["unlocked_by"].get("rationale", ""),
                    # The citation travels with the unlock, not just the internal
                    # decision — a route nobody can see is a route nobody can check.
                    "granting_authority": g["unlocked_by"].get("granting_authority"),
                    "edition": g["unlocked_by"].get("edition"),
                }
                for g in unlocked
            ]

        failures = [g for g in gate_results if not g["passed"]]
        if failures:
            # A hard-gate failure (with no unlocking hatch) excludes the candidate from
            # the ranked list, but it is returned (flagged, with reasons) so the "why
            # gated out" is visible — and it feeds the Loop-2 pull signal below.
            entry["gated"] = True
            entry["gate_failures"] = [g["name"] for g in failures]
            for g in failures:
                blocked_gates.setdefault(g["name"], g["reason"] or "")
            gated.append(entry)
        else:
            results.append(entry)

    # Loop-2 pull: a gate is blocking real candidates and no active hatch unlocks them
    # → emit a (deduped) pull signal naming the constraint, so a curator can ingest an
    # escape hatch. Best-effort telemetry; never blocks the match response.
    for gate_name, reason in blocked_gates.items():
        await maybe_record_gate_gap(
            gate_name=gate_name, gate_reason=reason, target_type=resolved_target
        )

    # Re-sort by the composite score because slots/overlap can reorder candidates
    # that the SQL layer ranked purely by cosine distance.
    results.sort(key=lambda r: (-r["score"], r["id"]))
    gated.sort(key=lambda r: (-r["score"], r["id"]))

    # A gate's reason quotes the candidate's own value ("... (got 320)"). Where the person
    # asking may not read that field, say only which requirement is unmet.
    for entry in results + gated:
        _hide_unreadable_gate_values(config, entry)

    # The picture beside each candidate (files/picture.py), by what this viewer may see.
    by_id = {c["id"]: c.get("profile") or {} for c in candidates}
    await attach_pictures(config, Viewer.of(viewer), [(e, by_id.get(e["id"], {})) for e in results + gated])

    # A plain-words "why this match" for every scored pair (match_story.py): built from
    # the breakdown above and fields both sides may see, no LLM call.
    if match_profile is not None:
        for entry in results + gated:
            entry["story"] = build_match_story(config, type_slug, self_fields, entry)

    out: dict[str, Any] = {
        "results": results,
        "total": len(results),
        "target_type": resolved_target,
    }
    if match_profile is not None:
        out["gated"] = gated
    return out


async def match_report(
    config: MarketplaceConfig,
    *,
    profile_id: str,
    type_slug: str,
    viewer: dict[str, Any],
    candidate_id: str,
) -> dict[str, Any]:
    """One pair seen from both sides.

    ``forward`` is the candidate as the viewer's own suggested_matches scores it.
    ``inverse`` is the viewer's profile as the candidate's own matching would score it:
    the same engine run from the other side, so asymmetries (a rule only one side has, a
    route that reads the other side) show up honestly. The inverse is computed as the
    candidate's owner, but it carries only the viewer's own fields, scores and gate
    outcomes; a rule the candidate set for itself (``value_field``) is reported without
    the candidate's requirement values, which may be private.
    """
    forward_all = await suggested_matches(
        config, profile_id=profile_id, type_slug=type_slug, viewer=viewer,
        limit=MAX_LIMIT, min_score=0.0,
    )
    forward = next(
        (e for e in forward_all["results"] + (forward_all.get("gated") or [])
         if e["id"] == candidate_id),
        None,
    )
    if forward is None:
        raise NotFoundError("This pair is not a match (screened out or not indexed)")

    inverse = None
    cand = await profiles_repo.get_profile_by_id(candidate_id)
    if cand and cand.get("status") == "active":
        cand_type = cand["participant_type"]
        try:
            inverse_all = await suggested_matches(
                config, profile_id=candidate_id, type_slug=cand_type,
                viewer={"_id": cand["user_id"], "role": "user"}, target_type=type_slug,
                limit=MAX_LIMIT, min_score=0.0,
            )
        except AppError:
            inverse_all = {"results": [], "gated": []}
        inverse = next(
            (e for e in inverse_all["results"] + (inverse_all.get("gated") or [])
             if e["id"] == profile_id),
            None,
        )
        if inverse is not None:
            inverse = _redact_searcher_requirements(config, inverse, cand_type)
    return {"forward": forward, "inverse": inverse}


def _hide_unreadable_gate_values(config: MarketplaceConfig, entry: dict[str, Any]) -> None:
    """Replace a gate reason that would quote a value the reader can't read (one not in the
    entry's ``fields``, which ``visible_fields`` already filtered for this reader)."""
    readable = entry.get("fields") or {}
    for g in (entry.get("score_breakdown") or {}).get("gates") or []:
        field = g.get("field")
        if not field or field in readable:
            continue
        schema = config.profile_schemas.get(entry.get("participant_type", ""))
        fd = schema.get_field(field) if schema else None
        neutral = f"{(fd.label if fd else field.replace('_', ' '))} doesn't meet this requirement"
        for key in ("reason", "blocked_reason"):
            if g.get(key):
                g[key] = neutral


def _redact_searcher_requirements(
    config: MarketplaceConfig, entry: dict[str, Any], searcher_type: str
) -> dict[str, Any]:
    """Strip the searcher's own requirement values from an entry shown to the candidate."""
    profile = config.discovery.matching.profile_for(entry.get("participant_type", ""))
    own_rules = {g.name for g in (profile.hard_gates if profile else []) if g.value_field}
    if not own_rules:
        return entry
    pt = config.get_type(searcher_type)
    who = (pt.name if pt else searcher_type).lower()
    neutral = f"doesn't meet this {who}'s own requirement"
    gates = []
    for g in (entry.get("score_breakdown", {}) or {}).get("gates", []) or []:
        if g.get("name") in own_rules:
            g = {**g, "reason": neutral if g.get("reason") else None,
                 "blocked_reason": neutral if g.get("blocked_reason") else None}
        gates.append(g)
    out = {**entry, "score_breakdown": {**entry.get("score_breakdown", {}), "gates": gates}}
    story = entry.get("story")
    if story:
        own_blocked = sum(1 for g in gates if g.get("name") in own_rules and not g.get("passed"))
        kept = [b for b in story.get("blocked", []) if not b.startswith("Your own requirement")]
        out["story"] = {**story, "blocked": kept + [f"This {who}'s own requirement isn't met."] * min(own_blocked, 1)}
        route = story.get("route")
        if route and route.get("gate") in own_rules:
            out["story"]["route"] = {**route, "would_have_blocked": neutral}
    return out


async def pair_block_reason(
    config: MarketplaceConfig, profile_a: dict[str, Any], profile_b: dict[str, Any]
) -> str | None:
    """Why this pair can't deal, checked from BOTH sides, or None.

    A hard rule often sits on one side's matching only (a buyer's certification rule
    screens suppliers; the suppliers' matching has no such rule), so a pair either side's
    matching blocks must stay blocked whoever starts the deal. The blocker screen counts
    too. Approved routes (escape hatches) still unlock, exactly as in matching. The
    reason is for logs and admins: callers facing a participant should not repeat it."""
    hatches = None
    for searcher, candidate in ((profile_a, profile_b), (profile_b, profile_a)):
        profile = config.discovery.matching.profile_for(candidate.get("participant_type", ""))
        if profile is None:
            continue
        s_fields = searcher.get("fields", {}) or {}
        c_fields = candidate.get("fields", {}) or {}
        if _blocked_by_screen(s_fields, c_fields, profile.blocker_screen):
            return "screened out"
        if not profile.hard_gates:
            continue
        if hatches is None:
            hatches = await active_escape_hatches()
        failed = [g for g in _evaluate_gates(c_fields, profile.hard_gates, hatches, s_fields)
                  if not g["passed"]]
        if failed:
            return failed[0].get("reason") or failed[0]["name"]
    return None


async def pair_route(
    config: MarketplaceConfig, profile_a: dict[str, Any], profile_b: dict[str, Any]
) -> dict[str, Any] | None:
    """The approved route that lets this pair through a hard rule, from either side, or
    None (no rule applied, or the pair passes outright). Carried onto a deal so its brief
    can say which route the deal depends on and what that route still requires."""
    hatches = None
    for searcher, candidate in ((profile_a, profile_b), (profile_b, profile_a)):
        profile = config.discovery.matching.profile_for(candidate.get("participant_type", ""))
        if profile is None or not profile.hard_gates:
            continue
        if hatches is None:
            hatches = await active_escape_hatches()
        labels = {g.name: g.label for g in profile.hard_gates}
        for g in _evaluate_gates(candidate.get("fields", {}) or {}, profile.hard_gates, hatches,
                                 searcher.get("fields", {}) or {}):
            if g.get("unlocked") and g.get("unlocked_by"):
                route = dict(g["unlocked_by"])
                route.pop("condition", None)
                route["gate"] = g["name"]
                route["rule"] = labels.get(g["name"]) or f"the {g['name'].replace('_', ' ')} rule"
                # A flag, not the engine's reason: the reason can carry one side's private
                # value (or a searcher's own requirement), and both parties see the deal.
                route["would_have_blocked"] = bool(g.get("blocked_reason"))
                return route
    return None


def _resolve_target_type(
    config: MarketplaceConfig,
    source_type_slug: str,
    target_type: str | None,
) -> str:
    """Pick which participant type to score against.

    If ``target_type`` is provided, validate it. Otherwise, default to the first
    participant type whose role is opposite the source's role
    (supply ↔ demand, with facilitators bridging either side).
    """
    source = config.get_type(source_type_slug)
    if source is None:
        raise NotFoundError("Unknown participant type")

    if target_type:
        if config.get_type(target_type) is None:
            raise NotFoundError("Unknown target participant type")
        if target_type == source_type_slug:
            raise AppError(
                "target_type must differ from the requesting profile's type",
                status_code=422,
            )
        return target_type

    opposite = _opposite_roles(source.role)
    for pt in config.participant_types:
        if pt.slug == source_type_slug:
            continue
        if pt.role in opposite:
            return pt.slug

    # Fall back: any other participant type.
    for pt in config.participant_types:
        if pt.slug != source_type_slug:
            return pt.slug

    raise AppError(
        "No counterpart participant types are configured",
        status_code=422,
    )


def _opposite_roles(role: str) -> set[str]:
    if role == "supply":
        return {"demand", "facilitator"}
    if role == "demand":
        return {"supply", "facilitator"}
    # Facilitator: match against either side.
    return {"supply", "demand"}


def _compute_field_overlap(
    filter_fields: list[str],
    source_fields: dict[str, Any],
    candidate_fields: dict[str, Any],
) -> float:
    """Mean overlap across configured filter_fields. Fields absent on either
    side contribute nothing; if no shared fields exist, returns 0.0.

    - Scalar values: 1.0 if equal, else 0.0
    - List values: Jaccard |A ∩ B| / |A ∪ B|
    - Mixed scalar/list: scalar is treated as a single-element set
    """
    if not filter_fields:
        return 0.0

    scores: list[float] = []
    for field_name in filter_fields:
        a = source_fields.get(field_name)
        b = candidate_fields.get(field_name)
        if a is None or b is None:
            continue
        if isinstance(a, list) or isinstance(b, list):
            a_set = set(a) if isinstance(a, list) else {a}
            b_set = set(b) if isinstance(b, list) else {b}
            union = a_set | b_set
            if not union:
                continue
            scores.append(len(a_set & b_set) / len(union))
        else:
            scores.append(1.0 if a == b else 0.0)

    if not scores:
        return 0.0
    return sum(scores) / len(scores)


# ── Config-driven slot scoring & hard gates (GAP-3) ───────────────────────

def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_date(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        try:
            # Accept a plain date ("2026-09-01") or the date portion of a datetime.
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def _to_date_range(v: Any) -> tuple[date, date] | None:
    """``[start, end]`` (ISO date/datetime strings) or ``{"start": ..., "end": ...}``.
    No new schema field type needed — this reads whatever JSON a `text`-typed field
    (or any other) happens to hold; the comparator is what gives it meaning."""
    if isinstance(v, dict):
        start, end = v.get("start"), v.get("end")
    elif isinstance(v, (list, tuple)) and len(v) == 2:
        start, end = v
    else:
        return None
    start_d, end_d = _to_date(start), _to_date(end)
    if start_d is None or end_d is None or start_d > end_d:
        return None
    return start_d, end_d


def _pair_score(comparator: str, a: Any, b: Any) -> float | None:
    """Compare one field on both sides into [0,1]; None when not comparable."""
    if a is None or b is None:
        return None
    if comparator == "jaccard":
        a_set = set(a) if isinstance(a, list) else {a}
        b_set = set(b) if isinstance(b, list) else {b}
        union = a_set | b_set
        return (len(a_set & b_set) / len(union)) if union else None
    if comparator == "numeric_proximity":
        na, nb = _num(a), _num(b)
        if na is None or nb is None:
            return None
        denom = max(abs(na), abs(nb), 1.0)
        return max(0.0, 1.0 - abs(na - nb) / denom)
    if comparator == "window_overlap":
        # Availability/need windows (GAP-18: temporal perishability as a load-bearing
        # matching dimension). Score = overlap length / union length of the two date
        # ranges — 1.0 for identical windows, 0.0 for adjacent-or-disjoint ones.
        ra, rb = _to_date_range(a), _to_date_range(b)
        if ra is None or rb is None:
            return None
        (a_start, a_end), (b_start, b_end) = ra, rb
        overlap_start, overlap_end = max(a_start, b_start), min(a_end, b_end)
        overlap_days = max(0, (overlap_end - overlap_start).days + 1)
        union_start, union_end = min(a_start, b_start), max(a_end, b_end)
        union_days = (union_end - union_start).days + 1
        return overlap_days / union_days if union_days > 0 else 0.0
    if comparator == "window_coverage":
        # Overlap measured against the SHORTER window: "the need falls inside the time I'm
        # available" is a full fit however much wider my availability is. Dividing by the
        # union (window_overlap) marks the flexible side down for being flexible.
        ra, rb = _to_date_range(a), _to_date_range(b)
        if ra is None or rb is None:
            return None
        (a_start, a_end), (b_start, b_end) = ra, rb
        overlap_days = max(0, (min(a_end, b_end) - max(a_start, b_start)).days + 1)
        shorter_days = min((a_end - a_start).days, (b_end - b_start).days) + 1
        return overlap_days / shorter_days if shorter_days > 0 else 0.0
    if comparator == "answer_agreement":
        agree, both = answer_agreement(a, b)
        return agree / both if both else None
    # scalar_eq (default)
    return 1.0 if a == b else 0.0


def answer_agreement(a: Any, b: Any) -> tuple[int, int]:
    """(questions answered alike, questions both sides answered) for answers stored as
    "<question>:<option>" tags. A tag without ":" is ignored; if one side lists the same
    question twice, its last answer counts."""
    def by_question(v: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        for tag in (v if isinstance(v, list) else [v] if v else []):
            question, _, option = str(tag).partition(":")
            if question and option:
                out[question] = option
        return out

    qa, qb = by_question(a), by_question(b)
    both = set(qa) & set(qb)
    return sum(1 for q in both if qa[q] == qb[q]), len(both)


def _slot_score(comparator: str, source_fields: dict[str, Any], cand_fields: dict[str, Any],
                fields: list[str]) -> float:
    """Mean of the per-field comparator scores for the slot's fields present on
    both sides. Returns 0.0 when no field is comparable."""
    scores = [
        s for f in fields
        if (s := _pair_score(comparator, source_fields.get(f), cand_fields.get(f))) is not None
    ]
    return sum(scores) / len(scores) if scores else 0.0


def reach_score(slot: Any, self_fields: dict[str, Any], cand_fields: dict[str, Any]) -> tuple[float, str]:
    """Can the two sides actually meet? (score, how, in words). See the ``reachability``
    comparator in marketplace_config.MatchSlot.

    Asks "does anything prevent this", not "did both sides give the same answers": a side
    willing to travel is never marked down because the other side didn't need it to.
      1.0  every slot field is the same on both sides ("same region")
      else the best ``reach.ways`` score whose condition holds, with its label
      0.0  no way across, or a slot field missing on either side
    then multiplied by every ``reach.factors`` entry whose condition holds."""
    labels = ", ".join(f.replace("_", " ") for f in slot.fields)
    values = [(self_fields.get(f), cand_fields.get(f)) for f in slot.fields]
    if any(a in (None, "", []) or b in (None, "", []) for a, b in values):
        return 0.0, f"{labels} missing"
    rules = slot.reach
    if all(str(a) == str(b) for a, b in values):
        score, how = 1.0, f"same {labels}"
    else:
        best = None
        for way in (rules.ways if rules else []):
            if _condition_passes(cand_fields, way.when, self_fields) and (best is None or way.score > best.score):
                best = way
        if best is None:
            return 0.0, f"different {labels}, and no way across"
        score, how = best.score, f"different {labels}; {best.label}" if best.label else f"different {labels}"
    for factor in (rules.factors if rules else []):
        if _condition_passes(cand_fields, factor.when, self_fields):
            score *= factor.factor
            if factor.label:
                how += f"; {factor.label}"
    return score, how


def _apply_op(val: Any, field: str, op: str, value: Any) -> tuple[bool, str]:
    """Evaluate one field predicate into (passed, reason). Shared by hard gates and
    escape-hatch conditions so both use identical semantics."""
    if op == "present":
        return (val not in (None, "", [])), f"{field} is required"
    if val is None:
        return False, f"{field} is missing"
    if op == "equals":
        return (val == value), f"{field} must equal {value!r} (got {val!r})"
    if op == "in":
        allowed = value if isinstance(value, list) else [value]
        vals = val if isinstance(val, list) else [val]
        return (any(v in allowed for v in vals)), f"{field} must be one of {allowed} (got {val!r})"
    if op == "covers":
        need = {str(v) for v in (value if isinstance(value, list) else [value]) if v not in (None, "")}
        have = {str(v) for v in (val if isinstance(val, list) else [val]) if v not in (None, "")}
        missing = sorted(need - have)
        return (not missing), f"{field} is missing {', '.join(missing)}"
    if op in ("gte", "lte"):
        nv, gv = _num(val), _num(value)
        if nv is None or gv is None:
            return False, f"{field} must be numeric to compare {op} {value!r} (got {val!r})"
        ok = nv >= gv if op == "gte" else nv <= gv
        return ok, f"{field} must be {op} {value} (got {val!r})"
    return True, ""


def gate_applies(gate: Any, self_fields: dict[str, Any] | None) -> bool:
    """A searcher-owned rule (``value_field``) applies only when the searcher has set it.
    With no searcher to read (a one-sided check), such a rule can't be judged, so it is
    not applied."""
    value_field = getattr(gate, "value_field", None)
    if not value_field:
        return True
    return (self_fields or {}).get(value_field) not in (None, "", [])


def _check_gate(
    val: Any, gate: Any, self_fields: dict[str, Any] | None = None
) -> tuple[bool, str]:
    if not gate_applies(gate, self_fields):
        return True, ""
    value_field = getattr(gate, "value_field", None)
    value = (self_fields or {}).get(value_field) if value_field else gate.value
    return _apply_op(val, gate.field, gate.op, value)


def _condition_passes(
    cand_fields: dict[str, Any],
    condition: dict[str, Any],
    self_fields: dict[str, Any] | None = None,
) -> bool:
    """Does a candidate satisfy an escape-hatch's alternative-compliance predicate?

    A route can depend on both sides of the pair (e.g. "this buyer accepts an equivalent
    certificate AND the supplier holds one in the buyer's category"), so a condition may be:
      - ``all``: a non-empty list of sub-conditions, every one of which must pass;
      - ``side: "searcher"``: read ``field`` from the searching profile, not the candidate;
      - ``value_field``: compare against the searcher's value of that field instead of
        the literal ``value``.
    With no searcher fields (or the searcher lacking a referenced field) such a predicate
    fails closed, so the gate is enforced normally."""
    self_fields = self_fields or {}
    if condition.get("all") is not None:
        subs = condition.get("all") or []
        return bool(subs) and all(_condition_passes(cand_fields, c, self_fields) for c in subs)
    field = condition.get("field")
    if not field:
        return False
    source = self_fields if condition.get("side") == "searcher" else cand_fields
    value = condition.get("value")
    if condition.get("value_field"):
        value = self_fields.get(condition["value_field"])
        if value in (None, "", []):
            return False
    passed, _ = _apply_op(source.get(field), field, condition.get("op", "equals"), value)
    return passed


def _blocked_by_screen(
    self_fields: dict[str, Any], cand_fields: dict[str, Any], rules: list[Any]
) -> bool:
    """True if either side's field matches a BlockerRule's `blocks_value`. Checked
    before scoring; see BlockerRule's docstring in marketplace_config.py."""
    for rule in rules:
        if self_fields.get(rule.field) == rule.blocks_value:
            return True
        if cand_fields.get(rule.field) == rule.blocks_value:
            return True
    return False


def _evaluate_gates(
    cand_fields: dict[str, Any],
    gates: list[Any],
    hatches_by_gate: dict[str, list[dict[str, Any]]] | None = None,
    self_fields: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every hard gate against a candidate's fields. A failed gate is
    re-checked against any active escape hatches for that gate (GAP-14): if the
    candidate satisfies a hatch's alternative-compliance condition, the gate is
    *unlocked* (passed, with the hatch's rationale) instead of excluding the match.
    A gate that is neither satisfied nor unlocked carries a human-readable reason.
    ``self_fields`` (the searching profile) is needed for searcher-owned rules
    (``value_field``) and two-sided hatch conditions; without it those don't apply."""
    hatches_by_gate = hatches_by_gate or {}
    out: list[dict[str, Any]] = []
    for gate in gates:
        passed, reason = _check_gate(cand_fields.get(gate.field), gate, self_fields)
        entry: dict[str, Any] = {"name": gate.name, "field": gate.field, "passed": passed,
                                 "reason": None}
        if not passed:
            unlocked_by = _first_unlocking_hatch(
                cand_fields, hatches_by_gate.get(gate.name, []), self_fields
            )
            if unlocked_by is not None:
                entry.update(passed=True, unlocked=True, unlocked_by=unlocked_by,
                             reason=None, blocked_reason=reason)
            else:
                entry["reason"] = reason
        out.append(entry)
    return out


def _is_citable_hatch(hatch: dict[str, Any]) -> bool:
    """A hatch may only unlock a gate once its route is actually cited and confirmed.

    "A route the platform inferred is not a route": an escape hatch with a
    plausible-sounding ``rationale`` but no ``granting_authority`` — the body and
    clause that actually grants it — is not distinguishable from a guess, and an
    ``evidence_status`` short of ``confirmed`` means nobody has verified the claim
    yet. Both are required before a hatch is allowed to override a hard gate; a
    hatch that fails this check simply never matches (as if it did not exist), so
    the gate it conditions is enforced normally.
    """
    return bool(hatch.get("granting_authority")) and hatch.get("evidence_status") == "confirmed"


def _first_unlocking_hatch(
    cand_fields: dict[str, Any],
    hatches: list[dict[str, Any]],
    self_fields: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The first escape hatch (if any) whose condition the candidate satisfies and
    whose route is cited and confirmed (see ``_is_citable_hatch``)."""
    for hatch in hatches:
        if not _is_citable_hatch(hatch):
            continue
        if _condition_passes(cand_fields, hatch.get("condition", {}), self_fields):
            return {
                "hatch_id": hatch.get("id"),
                "rationale": hatch.get("rationale", ""),
                "condition": hatch.get("condition", {}),
                "granting_authority": hatch.get("granting_authority"),
                "edition": hatch.get("edition"),
                # What the route still requires of the two sides before the work starts.
                "requires": list((hatch.get("metadata") or {}).get("requires") or []),
            }
    return None
