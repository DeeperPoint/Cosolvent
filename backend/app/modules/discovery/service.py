"""Unified search pipeline with config-driven access controls and retrieval modes."""

from __future__ import annotations

import logging
import re
from typing import Any

from app.core.exceptions import AppError, ForbiddenError, NotFoundError, ServiceUnavailableError, UnauthorizedError
from app.core.marketplace_config import MarketplaceConfig
from app.engine.permission_engine import check_permission, has_completed_required_onboarding
from app.modules.files.picture import attach_pictures
from app.engine.visibility_engine import (
    Viewer,
    ViewerTier,
    public_field_names,
    relations_to,
    visible_fields,
)
from app.modules.discovery import repository as repo
from app.modules.discovery.vector_service import (
    count_profile_vectors_strict,
    search_profile_vectors_strict,
    search_vectors,
)

logger = logging.getLogger("cosolvent.search")


async def search(
    config: MarketplaceConfig,
    query: str | None = None,
    filters: dict[str, Any] | None = None,
    participant_type: str | None = None,
    viewer: dict[str, Any] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Search profiles using either hybrid retrieval or strict RAG retrieval."""
    viewer_tier = _resolve_discovery_viewer_tier(config, viewer)
    search_types = _resolve_search_types(config, participant_type)
    normalized_filters = dict(filters or {})
    who = Viewer.of(viewer)
    _validate_filters(config, search_types, normalized_filters, viewer_tier, is_admin=who.is_admin)

    # Plain words ("barley growers in Canada, 500+ tonnes") read into exact conditions on the
    # fields this searcher may read of a stranger (discovery.plain_query): public ones, so a
    # condition can't be used to work out a hidden value. Private fields are never used.
    if query and participant_type and config.discovery.plain_query.enabled \
            and participant_type in config.profile_schemas:
        from app.modules.discovery.plain_query import interpret

        searched_schema = config.profile_schemas[participant_type]
        if who.is_admin:
            allowed = {f.name for f in searched_schema.all_fields if f.visibility != "private"}
        else:
            allowed = public_field_names(searched_schema)
        reading = interpret(config, participant_type, query, allowed)
        if reading.conditions:
            res = await _search_plain_words(
                config=config, query=query, reading=reading, filters=normalized_filters,
                type_slug=participant_type, viewer=who, page=page, page_size=page_size,
            )
            return await _drop_hidden(config, res, viewer)

    ai_cfg = config.discovery.ai
    if ai_cfg.profile_retrieval_mode == "rag_strict":
        docs, total = await _search_rag_strict(
            config=config,
            query=query,
            filters=normalized_filters,
            search_types=search_types,
            page=page,
            page_size=page_size,
        )
    else:
        docs, total = await _search_hybrid(
            config=config,
            query=query,
            filters=normalized_filters,
            search_types=search_types,
        )
        docs = _paginate(docs, page, page_size)

    relations = await relations_to(who, [str(d.get("user_id") or "") for d in docs], config)
    serialized = []
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for doc in docs:
        if not config.profile_schemas.get(doc["participant_type"]):
            continue
        relation = relations.get(str(doc.get("user_id") or ""), "other")
        entry = {
            "id": str(doc["id"]),
            "participant_type": doc["participant_type"],
            "fields": visible_fields(config, doc, relation),
            "score": doc.get("score"),
            "ai_profile": doc.get("ai_profile") if relation in ("owner", "admin") else None,
        }
        serialized.append(entry)
        rows.append((entry, doc))
    await attach_pictures(config, who, rows)

    return await _drop_hidden(
        config, {"results": serialized, "total": total, "page": page, "page_size": page_size}, viewer
    )


async def _drop_hidden(config: MarketplaceConfig, res: dict[str, Any], viewer: dict[str, Any] | None) -> dict[str, Any]:
    """Leave out profiles that hid from browse and search, or from this viewer by name
    (``privacy.hiding``; profiles/privacy.py). Nothing to do when no type may hide."""
    if not config.privacy.hiding:
        return res
    from app.modules.profiles.privacy import hidden_profile_ids

    hidden = await hidden_profile_ids(viewer, browsing=True)
    if hidden:
        before = len(res.get("results", []))
        res["results"] = [r for r in res.get("results", []) if str(r.get("id")) not in hidden]
        res["total"] = max(0, int(res.get("total") or 0) - (before - len(res["results"])))
    return res


async def _search_plain_words(
    *, config: MarketplaceConfig, query: str, reading: Any, filters: dict[str, Any], type_slug: str,
    viewer: Viewer, page: int, page_size: int,
) -> dict[str, Any]:
    """Every profile meeting all the conditions read from the words, ranked by how close the
    whole sentence is to the profile (vector search), then by the words left over. The response
    also says how the words were read (``understood``) and what was left (``leftover``)."""
    from app.modules.discovery.plain_query import matches

    schema = config.profile_schemas[type_slug]
    searchable = [f.name for f in schema.all_fields if f.searchable]
    docs = await repo.search_profiles(participant_type=type_slug, filters=filters, text_query=None,
                                      searchable_fields=searchable, skip=0, limit=None)
    kept = [d for d in docs if matches(d.get("fields", {}) or {}, reading.conditions)]

    vector_scores: dict[str, float] = {}
    if config.discovery.ai.vector_search_enabled and kept:
        try:
            from app.modules.ai.embedding_client import get_embedding

            rows = await search_vectors(await get_embedding(query), top_k=config.discovery.ai.max_vector_candidates,
                                        filter_dict={"participant_type": [type_slug]})
            vector_scores = {row["id"]: float(row["score"]) for row in rows}
        except Exception:
            logger.warning("Vector ranking failed for a plain-words search; using word matches", exc_info=True)

    ranked = sorted(
        kept,
        key=lambda d: (vector_scores.get(str(d["_id"]), 0.0),
                       _lexical_score(reading.leftover, d.get("fields", {}) or {}, searchable)),
        reverse=True,
    )
    shown = _paginate(ranked, max(page, 1), page_size)
    relations = await relations_to(viewer, [str(d.get("user_id") or "") for d in shown], config)
    results = [
        {
            "id": str(d["_id"]),
            "participant_type": type_slug,
            "fields": visible_fields(config, {**d, "participant_type": type_slug},
                                     relations.get(str(d.get("user_id") or ""), "other")),
            "score": vector_scores.get(str(d["_id"])),
            "ai_profile": None,
        }
        for d in shown
    ]
    await attach_pictures(config, viewer, list(zip(results, shown, strict=True)))
    return {"results": results, "total": len(ranked), "page": page, "page_size": page_size,
            "understood": reading.understood(), "leftover": reading.leftover}


async def list_type(
    config: MarketplaceConfig,
    type_slug: str,
    viewer: dict[str, Any] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Query-less catalog browse for one participant type -- distinct from
    ``search()``: gated by the *listed* type's own ``can_list`` permission, not by
    the viewer's ``can_search``, and needs no text query, filters, or vector search.
    A storefront-style "browse all" page, e.g. for a type with ``can_search: false``
    that should still be publicly browsable."""
    if config.get_type(type_slug) is None:
        raise NotFoundError("Unknown participant type")
    if not check_permission(config, type_slug, "can_list"):
        raise ForbiddenError(f"'{type_slug}' profiles are not listable")

    schema = config.profile_schemas.get(type_slug)
    if not schema:
        raise NotFoundError("No profile schema for type")

    page = max(page, 1)
    skip = (page - 1) * page_size

    docs = await repo.search_profiles(participant_type=type_slug, skip=skip, limit=page_size)
    total = await repo.count_profiles(participant_type=type_slug)

    who = Viewer.of(viewer)
    relations = await relations_to(who, [str(d.get("user_id") or "") for d in docs], config)
    serialized = [
        {
            "id": str(doc["_id"]),
            "participant_type": type_slug,
            "fields": visible_fields(config, {**doc, "participant_type": type_slug},
                                     relations.get(str(doc.get("user_id") or ""), "other")),
        }
        for doc in docs
    ]
    await attach_pictures(config, who, list(zip(serialized, docs, strict=True)))
    return await _drop_hidden(
        config, {"results": serialized, "total": total, "page": page, "page_size": page_size}, viewer
    )


def _resolve_discovery_viewer_tier(config: MarketplaceConfig, viewer: dict[str, Any] | None) -> ViewerTier:
    if viewer is None:
        if not config.discovery.access.anonymous_search_enabled:
            raise UnauthorizedError("Not authenticated")
        return "anonymous"

    if viewer.get("role") == "admin":
        return "authenticated"

    participant_type = str(viewer.get("participant_type", ""))
    if not check_permission(config, participant_type, "can_search"):
        raise ForbiddenError("Missing permission: can_search")
    if not has_completed_required_onboarding(config, viewer):
        raise ForbiddenError("Complete onboarding before using discovery")
    return "authenticated"


def _resolve_search_types(config: MarketplaceConfig, participant_type: str | None) -> list[str]:
    discoverable_types: list[str] = []
    for type_slug in config.discovery.searchable_types:
        pt = config.get_type(type_slug)
        if pt and pt.permissions.visible_in_search:
            discoverable_types.append(type_slug)

    if participant_type:
        if config.get_type(participant_type) is None:
            raise NotFoundError("Unknown participant type")
        if participant_type not in discoverable_types:
            raise NotFoundError("Participant type is not discoverable")
        return [participant_type]

    return discoverable_types


def _validate_filters(
    config: MarketplaceConfig,
    search_types: list[str],
    filters: dict[str, Any],
    viewer_tier: ViewerTier,
    *,
    is_admin: bool = False,
) -> None:
    if not filters:
        return

    allowed = set(config.discovery.filter_fields)
    unknown = sorted(set(filters) - allowed)
    if unknown:
        raise AppError(f"Unknown filter fields: {', '.join(unknown)}", status_code=422)

    if is_admin:
        return
    if viewer_tier == "anonymous":
        mode = config.discovery.access.anonymous_filter_mode
        if mode == "all":
            return
        if mode == "none":
            raise AppError("Anonymous filtering is disabled", status_code=422)
    # A filter runs over every profile of the searched types, so filtering on a field this
    # searcher can't read of a stranger would tell them its value by who comes back. Under
    # the ruling of 2026-12-20 a stranger reads public fields only, so a signed-in searcher
    # (not an admin) filters on public fields only, the same as anonymous ``public_only``.
    for filter_key in filters:
        matching_fields = 0
        for type_slug in search_types:
            schema = config.profile_schemas.get(type_slug)
            if not schema:
                continue
            field = schema.get_field(filter_key)
            if field is None:
                continue
            matching_fields += 1
            if field.visibility != "public":
                kind = "Anonymous filter" if viewer_tier == "anonymous" else "Filter"
                raise AppError(
                    f"{kind} '{filter_key}' is not allowed (must be public)",
                    status_code=422,
                )
        if matching_fields == 0:
            raise AppError(
                f"Filter '{filter_key}' is not applicable to the selected searchable types",
                status_code=422,
            )


async def _search_hybrid(
    *,
    config: MarketplaceConfig,
    query: str | None,
    filters: dict[str, Any],
    search_types: list[str],
) -> tuple[list[dict[str, Any]], int]:
    searchable_fields_by_type = {
        type_slug: [f.name for f in config.profile_schemas[type_slug].all_fields if f.searchable]
        for type_slug in search_types
        if type_slug in config.profile_schemas
    }

    vector_scores: dict[str, float] = {}
    query_embedding: list[float] | None = None
    if query and config.discovery.ai.vector_search_enabled:
        try:
            from app.modules.ai.embedding_client import get_embedding
            query_embedding = await get_embedding(query)
            vector_filter: dict[str, Any] = {"participant_type": search_types}
            vector_filter.update(filters)
            vector_results = await search_vectors(
                query_embedding,
                top_k=config.discovery.ai.max_vector_candidates,
                filter_dict=vector_filter,
            )
            vector_scores = {row["id"]: float(row["score"]) for row in vector_results}
        except Exception:
            logger.warning("Vector search failed, falling back to lexical ranking", exc_info=True)

    all_docs: list[dict[str, Any]] = []
    for type_slug in search_types:
        searchable_fields = searchable_fields_by_type.get(type_slug, [])
        docs = await repo.search_profiles(
            participant_type=type_slug,
            filters=filters,
            text_query=query,
            searchable_fields=searchable_fields,
            skip=0,
            limit=None,
        )
        for doc in docs:
            doc_id = str(doc["_id"])
            lexical_score = _lexical_score(query, doc.get("fields", {}), searchable_fields)
            vector_score = vector_scores.get(doc_id, 0.0)
            ranking_score = vector_score if query_embedding is not None else lexical_score
            all_docs.append({
                "id": doc_id,
                "user_id": doc.get("user_id"),
                "sharing": doc.get("sharing"),
                "is_synthetic": doc.get("is_synthetic"),
                "participant_type": type_slug,
                "fields": doc.get("fields", {}),
                "score": ranking_score,
                "_vector_score": vector_score,
                "_lexical_score": lexical_score,
                "_updated_at": str(doc.get("updated_at", "")),
            })

    total = 0
    for type_slug in search_types:
        total += await repo.count_profiles(
            participant_type=type_slug,
            filters=filters,
            text_query=query,
            searchable_fields=searchable_fields_by_type.get(type_slug, []),
        )

    _sort_ranked_docs(all_docs)
    return all_docs, total


async def _search_rag_strict(
    *,
    config: MarketplaceConfig,
    query: str | None,
    filters: dict[str, Any],
    search_types: list[str],
    page: int,
    page_size: int,
) -> tuple[list[dict[str, Any]], int]:
    if not query or not query.strip():
        return [], 0

    if not config.discovery.ai.vector_search_enabled:
        if config.discovery.ai.rag_failure_behavior == "empty":
            return [], 0
        raise ServiceUnavailableError("Discovery retrieval unavailable: vector search is not configured")

    try:
        from app.modules.ai.embedding_client import get_embedding
        query_embedding = await get_embedding(query)
    except Exception as exc:
        if config.discovery.ai.rag_failure_behavior == "empty":
            logger.warning("Embedding generation failed in rag_strict mode", exc_info=True)
            return [], 0
        raise ServiceUnavailableError("Discovery retrieval unavailable: embedding generation failed") from exc

    offset = (page - 1) * page_size

    try:
        total = await count_profile_vectors_strict(
            query_embedding,
            participant_types=search_types,
            filters=filters,
            min_score=config.discovery.ai.profile_similarity_threshold,
        )
        rows = await search_profile_vectors_strict(
            query_embedding,
            participant_types=search_types,
            filters=filters,
            min_score=config.discovery.ai.profile_similarity_threshold,
            offset=offset,
            limit=page_size,
        )
    except Exception as exc:
        if config.discovery.ai.rag_failure_behavior == "empty":
            logger.warning("Vector retrieval failed in rag_strict mode", exc_info=True)
            return [], 0
        raise ServiceUnavailableError("Discovery retrieval unavailable: vector search failed") from exc

    docs = []
    for row in rows:
        profile = row.get("profile", {})
        docs.append({
            "id": row["id"],
            "user_id": profile.get("user_id"),
            "sharing": profile.get("sharing"),
            "is_synthetic": profile.get("is_synthetic"),
            "participant_type": profile.get("participant_type", ""),
            "fields": profile.get("fields", {}),
            "score": float(row.get("score", 0.0)),
            "_vector_score": float(row.get("score", 0.0)),
            "_lexical_score": 0.0,
            "_updated_at": str(profile.get("updated_at", "")),
        })
    _sort_ranked_docs(docs)
    return docs, total


def _paginate(items: list[dict[str, Any]], page: int, page_size: int) -> list[dict[str, Any]]:
    start = (page - 1) * page_size
    end = start + page_size
    return items[start:end]


def _sort_ranked_docs(docs: list[dict[str, Any]]) -> None:
    docs.sort(key=lambda d: str(d.get("id", "")))
    docs.sort(key=lambda d: d.get("_updated_at", ""), reverse=True)
    docs.sort(key=lambda d: float(d.get("_lexical_score", 0.0)), reverse=True)
    docs.sort(key=lambda d: float(d.get("_vector_score", 0.0)), reverse=True)


def _lexical_score(query: str | None, fields: dict[str, Any], searchable_fields: list[str]) -> float:
    if not query:
        return 0.0
    query_text = query.strip()
    if not query_text:
        return 0.0

    token_candidates = [query_text]
    token_candidates.extend(part for part in re.split(r"\s+", query_text) if part)
    tokens = list(dict.fromkeys(token_candidates))

    score = 0.0
    for field_name in searchable_fields:
        value = fields.get(field_name)
        if value is None:
            continue
        haystack = " ".join(str(v) for v in value) if isinstance(value, list) else str(value)
        for token in tokens:
            if re.search(re.escape(token), haystack, flags=re.IGNORECASE):
                score += 1.0
    return score
