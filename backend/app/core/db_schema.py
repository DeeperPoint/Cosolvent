"""Database schema definitions for Postgres + pgvector."""

from __future__ import annotations

import uuid

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Column,
    Computed,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, JSONB, TSVECTOR, UUID

metadata = MetaData()

DOCUMENT_COLLECTIONS = [
    "users",
    "sessions",
    # Non-ambient credentials for callers with no cookie jar — native apps and
    # server-to-server integrations (GAP-1). Stores a hash, never the key itself,
    # so a leaked database yields no usable credentials.
    "api_keys",
    # Authentication audit trail: issuance, use and revocation of credentials.
    "auth_audit",
    "profiles",
    "drafts",
    "applications",
    "files",
    "private_assets",
    "conversations",
    "conversation_participants",
    "messages",
    "deals",
    # Story Progression System (GAP-4): the deal's witnessed story-version chain.
    # Versions are immutable; responses and consents are the event-sourced source of
    # truth from which milestone/deal state is derived (never a free-standing flag).
    "story_versions",
    "version_responses",
    "consent_records",
    "notifications",
    # Post-handoff bidirectional ratings (roadmap §9.2 reputation system / trust
    # stage 6 "post-transaction evaluation"). One row per (deal, rater, ratee).
    "deal_ratings",
    "faqs",
    # Pre-computed showcase cache (MarketForge Phase 6a "Mode 1"): baked match
    # results and curated knowledge Q&A so a public demo instance never needs a
    # live vector search or LLM call per visitor. One row per (kind, cache_key).
    "showcase_cache",
    "ai_documents",
    "ai_prompts",
    "ai_llm_settings",
    "ai_chat_threads",
    "ai_chat_messages",
    # Temporary compatibility table while services are migrated.
    "ai_chat_history",
    # Append-only record of what happened in the market: profile edits, approvals,
    # population loads, precompute runs, deal milestones. Read as one feed per
    # market and as the audit trail of a single profile.
    "activity_events",
    # One row per showcase precompute run, and one per scored pairing in it. The
    # showcase cache only holds the latest result; these keep the history, so a
    # score can be compared with what the same pairing scored a run ago.
    "match_runs",
    "match_ledger",
]


def _doc_table(name: str) -> Table:
    return Table(
        name,
        metadata,
        Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        Column("data", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
        Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    )


DOC_TABLES: dict[str, Table] = {name: _doc_table(name) for name in DOCUMENT_COLLECTIONS}

ai_document_chunks = Table(
    "ai_document_chunks",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column(
        "document_id",
        UUID(as_uuid=True),
        ForeignKey("ai_documents.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("chunk_index", Integer, nullable=False),
    Column("chunk_text", Text, nullable=False),
    Column("embedding", Vector(1536), nullable=False),
    Column("chunk_metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    UniqueConstraint("document_id", "chunk_index", name="uq_ai_document_chunks_document_chunk"),
)

profile_vectors = Table(
    "profile_vectors",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column(
        "profile_id",
        UUID(as_uuid=True),
        ForeignKey("profiles.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    ),
    Column("embedding", Vector(1536), nullable=False),
    Column("vector_metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
)


# Knowledge Slot — sponsor-curated reference library (CommonContext output).
# Unlike ai_document_chunks (per-participant uploads), these are vertical-wide
# reference documents (contracts, standards, regulations) loaded by the sponsor and
# queried by the marketplace AI at runtime. See MarketForge ks-to-cosolvent contract.
reference_library = Table(
    "reference_library",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column("source_doc_id", UUID(as_uuid=True), nullable=False),
    Column("vertical", Text, nullable=False),
    Column("chunk_text", Text, nullable=False),
    # A real chunk (a whole converted document section, in practice) routinely runs
    # past Postgres's btree row-size limit (~2704 bytes at the default 8KB page size)
    # — indexing chunk_text directly failed on ordinary Wikipedia-length prose the
    # first time this table was loaded with real (non-synthetic-sample) content.
    # Dedup on a fixed-size hash of it instead; server-computed so every writer gets
    # it for free (see knowledge/service.py::normalize_record, which never sets it).
    Column("chunk_text_hash", Text, Computed("md5(chunk_text)", persisted=True)),
    # Lexical half of retrieval. Generated and stored for the same reason as the
    # hash above: every writer gets it without knowing it exists. The text search
    # configuration is named rather than defaulted because to_tsvector(text) is
    # only STABLE — Postgres rejects it in a generated column, and an index whose
    # meaning follows a session GUC is a trap on restore.
    Column("chunk_tsv", TSVECTOR, Computed("to_tsvector('english', chunk_text)", persisted=True)),
    Column("embedding", Vector(1536), nullable=False),
    Column("reference_metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    UniqueConstraint("source_doc_id", "chunk_text_hash", name="uq_reference_library_doc_chunk"),
)


# Loop-2 "Pull Signal" (GAP-14): knowledge gaps detected either by wiki-lint (CommonContext
# emits here via gap_signal.py) or at query time when the reference library can't answer well.
# The curation side reads these to decide what knowledge to acquire next.
knowledge_gap_signals = Table(
    "knowledge_gap_signals",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column("query", Text, nullable=False),
    Column("topic_needed", Text, nullable=False, server_default=text("''")),
    Column("jurisdiction_needed", Text, nullable=False, server_default=text("''")),
    Column("gap_description", Text, nullable=False, server_default=text("''")),
    Column("metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default=text("'open'")),
    Column("vertical", Text, nullable=True),
    Column("filters", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # Why the gap was recorded: "no_matching_chunks" | "model_not_covered" |
    # "answer_without_citation" | "match_gate_blocked". Defaulted so writers that don't
    # classify a reason (e.g. record_gap_signal) still satisfy the NOT NULL constraint.
    Column("reason", Text, nullable=False, server_default=text("''")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
)


# Loop-2 escape hatches (GAP-14, payoff half): curator-ingested alternative-compliance
# rules that make a hard match gate *conditional*. When a candidate fails a gate
# (`gate_name`) but satisfies this hatch's `condition` (an alternative predicate on the
# candidate's fields), the matching engine unlocks the gate instead of excluding the
# candidate — the "Match is unlocked!" moment of The Regulatory Escape Hatch.
escape_hatches = Table(
    "escape_hatches",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column("vertical", Text, nullable=True),
    # The hard-gate this hatch conditions (matches HardGate.name in the matching config).
    Column("gate_name", Text, nullable=False),
    # Alternative-compliance predicate: {"field": ..., "op": ..., "value": ...}, same
    # shape/semantics as a HardGate. If it passes, the blocked gate is unlocked.
    Column("condition", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # Human-readable "why this unlocks" shown on the match (e.g. "holds CWB W59-002").
    Column("rationale", Text, nullable=False, server_default=text("''")),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    # Structured provenance (MarketForge "alternative routes" design). Free-text
    # `rationale` and the generic `hatch_metadata` blob let an unlock be shipped with
    # nothing behind it but a plausible-sounding sentence — these three fields make the
    # citation a first-class, queryable part of the record instead of prose a curator
    # might have skipped:
    #   - granting_authority: the body + clause that actually grants the route (e.g.
    #     "UL 9540A Ed. 4 §8.3"). Nullable only for pre-existing rows; a hatch created
    #     from here on must set it — "a route the platform inferred is not a route."
    #   - edition: what the route is versioned against. A provision valid under one
    #     edition may not survive the next; this ages the hatch by edition, not by date.
    #   - evidence_status: confirmed | unconfirmed | refuted — travels with the claim so
    #     an unlock can be told apart from a claim nobody has verified yet.
    Column("granting_authority", Text, nullable=True),
    Column("edition", Text, nullable=True),
    Column("evidence_status", Text, nullable=False, server_default=text("'unconfirmed'")),
    Column("hatch_metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
)


# Deferred matching: a participant's interest outlives the request that expressed it.
#
# Matching was computed inside a search request and thrown away. That answers "who
# matches me now" and cannot answer "tell me when someone does", so a supplier who
# arrives in March never reaches a buyer who looked in January. These two tables are
# the memory that makes the second question answerable.
#
# `expires_at` is the load-bearing column, not a housekeeping one. The dynamic-matching
# literature splits on whether to match greedily or wait to thicken the market, and the
# deciding variable is what you know about how long a participant stays available
# (Bäumler et al., EC'23). Here that is not unknown and not elicited: capacity for Q3 is
# available until Q3, a harvest until it is sold. Because the bound is known, matching on
# arrival is near-optimal and no waiting policy is needed -- which is why there is no
# batching window anywhere in this feature.
standing_interests = Table(
    "standing_interests",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column(
        "profile_id",
        UUID(as_uuid=True),
        ForeignKey("profiles.id", ondelete="CASCADE"),
        nullable=False,
    ),
    # The owner's own type, denormalized so the sweep can select a batch without
    # joining profiles for every row.
    Column("participant_type", Text, nullable=False),
    # The counterpart type sought. Matching is directional: this is the type whose
    # arrivals should be scored against this interest.
    Column("target_type", Text, nullable=False),
    # Structured conditions, same shape as a search's filters.
    Column("criteria", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # Below this composite score a candidate is not recorded at all. Per-interest
    # because one participant may be broad about one need and narrow about another.
    Column("min_score", DOUBLE_PRECISION, nullable=False, server_default=text("0.0")),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    # The known availability bound. NULL means open-ended.
    Column("expires_at", DateTime(timezone=True), nullable=True),
    # Sweep cursor: the high-water mark of candidate `updated_at` already considered.
    # NULL means never swept, so the first sweep considers the whole target population.
    Column("last_swept_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
)

# One row per (interest, candidate) that scored at or above the interest's threshold.
#
# The unique constraint is the dedup guarantee and it is deliberately in the database
# rather than in the services. The arrival path and the sweep can race on the same pair
# -- that is by design, the sweep exists to catch what arrival missed -- and only a
# constraint makes the loser of that race a silent no-op instead of a second
# notification to a participant.
interest_matches = Table(
    "interest_matches",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
    Column(
        "interest_id",
        UUID(as_uuid=True),
        ForeignKey("standing_interests.id", ondelete="CASCADE"),
        nullable=False,
    ),
    # The interest owner, denormalized so "my matches" needs no join.
    Column("profile_id", UUID(as_uuid=True), nullable=False),
    Column(
        "candidate_profile_id",
        UUID(as_uuid=True),
        ForeignKey("profiles.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("score", DOUBLE_PRECISION, nullable=False),
    Column("score_breakdown", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # new -> notified -> seen -> dismissed, or stale when a profile edit invalidated it.
    Column("state", Text, nullable=False, server_default=text("'new'")),
    # Which code scored this row (discovery/scoring.py SCORER_VERSION). Without it a
    # scoring change leaves the table holding two incompatible score populations with
    # no way to tell them apart.
    Column("scorer_version", Text, nullable=False, server_default=text("'1'")),
    # Which path wrote it: "arrival" or "sweep". The ratio is the measurement that says
    # whether the sweep is still earning its keep.
    Column("matched_by", Text, nullable=False, server_default=text("'arrival'")),
    Column("matched_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("NOW()")),
    UniqueConstraint(
        "interest_id", "candidate_profile_id", name="uq_interest_matches_interest_candidate"
    ),
)


def table_for_collection(name: str) -> Table:
    table = DOC_TABLES.get(name)
    if table is None:
        raise KeyError(f"Unknown collection: {name}")
    return table
