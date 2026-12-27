"""YAML marketplace config loader + Pydantic validation models.

The marketplace.yaml file is the single source of truth for all runtime behaviour.
This module loads it, validates it, and exposes typed models for the rest of the app.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ROLE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")

# Max participant types allowed in one marketplace. Raised from the original MVP cap
# of 3 (ROADMAP "Conflict C3") so a market can have multiple types per role kind.
MAX_PARTICIPANT_TYPES = 8

_RESERVED_ROLE_SLUGS = {
    "admin",
    "auth",
    "search",
    "files",
    "notifications",
    "setup",
    "docs",
    "openapi",
    "roles",
    "ws",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Field definition inside a profile schema section ──────────────────────

_VALID_ACCEPTED_TYPES = {"image", "pdf", "document"}


class FieldDefinition(StrictModel):
    name: str
    label: str
    type: Literal["text", "number", "select", "multi_select", "date", "date_range", "file", "files", "rich_text", "location"]
    required: bool = False
    options: list[str] | None = None
    accepted_types: list[str] | None = None
    visibility: Literal["public", "protected", "private"] = "public"
    searchable: bool = False
    #: The reveal level at which another party may read this field (engine/visibility_engine.py).
    #: ``contact``: an identification or contact field, shown to a counterparty once both have
    #: opted in (their shared deal is at the final disclosure level). More levels can be added
    #: to this list later; only ``contact`` exists now.
    reveal: Literal["contact"] | None = None

    @model_validator(mode="after")
    def reveal_not_on_private(self) -> FieldDefinition:
        if self.reveal is not None and self.visibility == "private":
            raise ValueError(
                f"field '{self.name}': a private field is never shown to another user, so it "
                f"cannot have reveal: {self.reveal}; make it protected"
            )
        return self

    @field_validator("options")
    @classmethod
    def options_required_for_select(cls, v: list[str] | None, info) -> list[str] | None:
        if info.data.get("type") in ("select", "multi_select") and not v:
            raise ValueError("options required for select/multi_select fields")
        return v

    @field_validator("accepted_types")
    @classmethod
    def validate_accepted_types(cls, v: list[str] | None, info) -> list[str] | None:
        field_type = info.data.get("type")
        if field_type != "files":
            if v is not None:
                raise ValueError("accepted_types is only valid for 'files' field type")
            return None
        if v is None:
            return ["image", "pdf"]
        invalid = set(v) - _VALID_ACCEPTED_TYPES
        if invalid:
            raise ValueError(f"Invalid accepted_types: {sorted(invalid)}. Valid: {sorted(_VALID_ACCEPTED_TYPES)}")
        return v


#: The field holding a participant's picture as a path (files/picture.py). Every profile schema
#: has it: the engine adds it where a market doesn't declare it, so an import never drops it.
IMAGE_FIELD = "profile_image"


def _image_field() -> FieldDefinition:
    return FieldDefinition(name=IMAGE_FIELD, label="Profile Image", type="file", required=False,
                           visibility="public", searchable=False)


class ProfileSection(StrictModel):
    name: str
    fields: list[FieldDefinition]


class ProfileSchema(StrictModel):
    sections: list[ProfileSection]

    @model_validator(mode="after")
    def _has_image_field(self) -> ProfileSchema:
        declared = self.get_field(IMAGE_FIELD)
        if declared is None:
            if self.sections:
                self.sections[0].fields.append(_image_field())
            else:
                self.sections.append(ProfileSection(name="Profile", fields=[_image_field()]))
        elif declared.type != "file" or declared.required:
            raise ValueError(
                f"field '{IMAGE_FIELD}' holds the participant's picture: it must be an optional "
                f"'file' field"
            )
        return self

    @property
    def all_fields(self) -> list[FieldDefinition]:
        return [f for s in self.sections for f in s.fields]

    def get_field(self, name: str) -> FieldDefinition | None:
        for f in self.all_fields:
            if f.name == name:
                return f
        return None


# ── Participant type permissions ──────────────────────────────────────────

class ParticipantPermissions(StrictModel):
    can_list: bool = False
    can_search: bool = False
    can_initiate_conversation: bool = False
    can_receive_conversation: bool = False
    can_share_private_assets: bool = False
    requires_onboarding: bool = True
    requires_approval: bool = False
    visible_in_search: bool = False


class ParticipantType(StrictModel):
    name: str
    slug: str
    role: Literal["supply", "demand", "facilitator"]
    permissions: ParticipantPermissions


# ── Onboarding settings per type ─────────────────────────────────────────

class OnboardingConfig(StrictModel):
    requires_approval: bool = True
    approval_type: Literal["manual", "auto"] = "manual"
    document_upload_required: bool = False
    ai_extraction_enabled: bool = False
    ai_profile_generation: bool = False
    welcome_email_on_approval: bool = True
    profile_completeness_threshold: int = 100

    @field_validator("profile_completeness_threshold")
    @classmethod
    def validate_completeness_threshold(cls, v: int) -> int:
        if v < 0 or v > 100:
            raise ValueError("profile_completeness_threshold must be between 0 and 100")
        return v


# ── Communication rules ──────────────────────────────────────────────────

class ConversationRule(StrictModel):
    initiator: str
    receiver: str
    requires_approval: bool = True


class CommunicationConfig(StrictModel):
    conversation_rules: list[ConversationRule]
    #: per participant type, the profile fields shown next to each person in the inbox and
    #: chat header, so two people of the same type can be told apart ("Barley · Canada").
    #: Each must be a non-private field; it is still filtered by discovery visibility.
    summary_fields: dict[str, list[str]] = {}


# ── Discovery / AI settings ──────────────────────────────────────────────

class ResultVisibility(StrictModel):
    """Deprecated: still accepted so existing market files load, but it no longer decides what
    a person sees. Every path uses ``visible_fields`` (engine/visibility_engine.py), under which
    another participant sees ``public`` fields only until both sides opt in."""
    anonymous: Literal["public"] = "public"
    authenticated: Literal["public", "protected"] = "protected"


class AIDiscoveryConfig(StrictModel):
    vector_search_enabled: bool = True
    rag_query_enabled: bool = True
    follow_up_suggestions: bool = True
    profile_retrieval_mode: Literal["hybrid", "rag_strict"] = "hybrid"
    rag_failure_behavior: Literal["service_unavailable", "empty"] = "service_unavailable"
    profile_similarity_threshold: float = 0.25
    max_vector_candidates: int = 500

    @field_validator("profile_similarity_threshold")
    @classmethod
    def validate_similarity_threshold(cls, v: float) -> float:
        if v < 0 or v > 1:
            raise ValueError("profile_similarity_threshold must be between 0 and 1")
        return v

    @field_validator("max_vector_candidates")
    @classmethod
    def validate_max_vector_candidates(cls, v: int) -> int:
        if v < 1:
            raise ValueError("max_vector_candidates must be >= 1")
        return v


class DiscoveryAccessConfig(StrictModel):
    anonymous_search_enabled: bool = False
    anonymous_filter_mode: Literal["public_only", "none", "all"] = "public_only"


# ── Match scoring & gating (GAP-3) ────────────────────────────────────────
# A weighted, config-driven scoring model layered over semantic similarity:
# composite = vector_weight * vector + Σ slot.weight * slot_score, and hard gates
# that exclude structurally incompatible candidates before they are ranked.

class MatchSlot(StrictModel):
    """One weighted soft dimension of the match score."""
    name: str
    fields: list[str]
    # How the slot's fields are compared into a [0,1] score:
    #   scalar_eq         — 1.0 if equal, else 0.0 (per field, averaged)
    #   jaccard           — set overlap (lists, or scalars as singletons)
    #   numeric_proximity — 1 - normalized absolute difference
    #   window_overlap    — date-range overlap / union (GAP-18: temporal
    #                       perishability, e.g. availability window vs. needed-by
    #                       window). Field value: [start, end] or {"start","end"}.
    #   window_coverage   — date-range overlap / the SHORTER window: 1.0 when one side's
    #                       window sits wholly inside the other's, so the side with the
    #                       wider window (always available, always buying) is never marked
    #                       down for being flexible. Same field shape as window_overlap.
    #   answer_agreement  — answers to shared questions, stored as "<question>:<option>"
    #                       tags (a list, or one tag): the share of questions BOTH sides
    #                       answered where they chose the same option. A question only one
    #                       side answered counts neither for nor against.
    #   reachability      — can the two sides actually meet? 1.0 when every one of the
    #                       slot's fields (e.g. region) is the same on both sides; otherwise
    #                       the best ``reach.ways`` score whose condition holds (a way across:
    #                       the buyer collects, both sides travel, ...), else 0.0. Then each
    #                       ``reach.factors`` whose condition holds multiplies the score
    #                       (a shortfall that lowers the fit without blocking anyone).
    comparator: Literal[
        "scalar_eq", "jaccard", "numeric_proximity", "window_overlap",
        "window_coverage", "answer_agreement", "reachability",
    ] = "scalar_eq"
    weight: float = Field(ge=0.0, le=1.0)
    reach: "ReachRules | None" = None

    @model_validator(mode="after")
    def _reach_only_for_reachability(self) -> "MatchSlot":
        if self.reach is not None and self.comparator != "reachability":
            raise ValueError(f"matching slot '{self.name}': 'reach' only applies to comparator reachability")
        return self


class ReachWay(StrictModel):
    """One way two sides in different places can still meet. ``when`` is a route-style
    condition: ``{field, op, value}`` read from the candidate, ``side: searcher`` to read the
    searching profile, ``value_field`` to compare with the searcher's own value, or
    ``all: [...]`` for several at once."""
    score: float = Field(ge=0.0, le=1.0)
    label: str = ""
    when: dict[str, Any]


class ReachFactor(StrictModel):
    """Multiplies the reachability score when ``when`` holds (e.g. 0.5 when the buyer needs
    refrigerated transport and the supplier has none)."""
    factor: float = Field(ge=0.0, le=1.0)
    label: str = ""
    when: dict[str, Any]


class ReachRules(StrictModel):
    ways: list[ReachWay] = []
    factors: list[ReachFactor] = []


MatchSlot.model_rebuild()


class HardGate(StrictModel):
    """A mandatory condition on a candidate field; failing it excludes the match.

    ``value`` fixes the rule for every searcher. ``value_field`` instead makes it each
    searcher's own: the required value is read from that field of the SEARCHING profile,
    and a searcher who left that field empty sets no rule (the gate passes). E.g. a buyer
    lists the certifications it requires, and only suppliers holding all of them pass:
    ``{field: certifications, op: covers, value_field: required_certifications}``.

    ``op``:
      equals / in / gte / lte — compare the candidate's value with the required one
      present                 — the candidate's field is filled in (no value needed)
      covers                  — the candidate's list holds every item of the required list
    """
    name: str
    field: str
    op: Literal["equals", "in", "gte", "lte", "present", "covers"] = "equals"
    value: Any = None  # unused for op == "present", or when value_field is set
    value_field: str | None = None
    #: the rule in plain words, for deal briefs ("the buyer's rule that every supplier is
    #: certified organic"). Default: "the <name> rule".
    label: str | None = None

    @model_validator(mode="after")
    def _one_source_of_the_required_value(self) -> "HardGate":
        if self.value_field and self.value is not None:
            raise ValueError(
                f"hard_gate '{self.name}': set either value or value_field, not both"
            )
        if self.value_field and self.op == "present":
            raise ValueError(
                f"hard_gate '{self.name}': op 'present' takes no value, so value_field has no effect"
            )
        return self


class BlockerRule(StrictModel):
    """A mutual, symmetric pre-gate (GAP-18b): checked against BOTH sides of a
    candidate pair, before scoring and before hard_gates. If either the viewer's
    own field or the candidate's field equals ``blocks_value``, the pair never
    proposes. Unlike HardGate, a blocker carries no reason and no per-gate entry
    in score_breakdown -- the exclusion is indistinguishable from "no match
    found" on both sides, which is the point: neither party learns whether they
    or the other side was the one who failed it."""
    name: str
    field: str
    blocks_value: Any = True


class ScoreModifier(StrictModel):
    """An additive, never-negative bonus to the composite score (GAP-18c).

    Unlike a MatchSlot, a modifier sits outside the weights-sum-to-1.0 budget: it
    is a bonus layered on top of the composite, so adding one never has to steal
    weight from an existing dimension, and its absence never counts against a
    candidate (floor is 0.0, never a penalty). No partial credit -- the field
    being present (non-empty) adds the full ``max_bonus``; the *degree* of
    evidence belongs to the prompt/curation layer, not the engine."""
    name: str
    field: str
    max_bonus: float = Field(ge=0.0, le=1.0)


class MatchProfile(StrictModel):
    """The scoring weight table + gates used against one target type."""
    vector_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    slots: list[MatchSlot] = []
    hard_gates: list[HardGate] = []
    blocker_screen: list[BlockerRule] = []
    modifiers: list[ScoreModifier] = []

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> "MatchProfile":
        total = self.vector_weight + sum(s.weight for s in self.slots)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f"matching weights must sum to 1.0 (vector_weight + slot weights = {total:.4f})"
            )
        names = [s.name for s in self.slots]
        if len(names) != len(set(names)):
            raise ValueError("matching slot names must be unique")
        return self


class MatchingConfig(StrictModel):
    """Optional per-target scoring/gating. Absent → the engine uses its legacy
    semantic + field-overlap blend, so existing configs keep working unchanged."""
    default: MatchProfile | None = None
    per_target: dict[str, MatchProfile] = {}

    def profile_for(self, target_type: str) -> MatchProfile | None:
        return self.per_target.get(target_type) or self.default


class PlainQueryNumber(StrictModel):
    """Read "<n>+ <unit>", "at least <n> <unit>" or "under <n> <unit>" into a minimum or
    maximum on a number field, e.g. ``{field: annual_production, units: [tonnes, t]}``."""
    field: str
    units: list[str] = Field(min_length=1)
    #: how the reading is shown back ("at least 5 yrs"); default: the first unit
    label: str | None = None


class PlainQueryConfig(StrictModel):
    """Plain-words search: words in the search box read into exact conditions on fields the
    searcher may see. Every option of a visible select field names itself; ``synonyms`` adds
    other words per field (``{field: {phrase: value or [values]}}``)."""
    enabled: bool = False
    #: limit the select fields read from options (default: every visible select field)
    fields: list[str] | None = None
    synonyms: dict[str, dict[str, str | list[str]]] = {}
    numbers: list[PlainQueryNumber] = []
    #: words to ignore on top of the built-in list (e.g. "grower", "supplier")
    stopwords: list[str] = []


class DiscoveryConfig(StrictModel):
    searchable_types: list[str]
    filter_fields: list[str] = []
    result_visibility: ResultVisibility = ResultVisibility()
    ai: AIDiscoveryConfig = AIDiscoveryConfig()
    access: DiscoveryAccessConfig = DiscoveryAccessConfig()
    matching: MatchingConfig = MatchingConfig()
    plain_query: PlainQueryConfig = PlainQueryConfig()


# ── Marketplace identity ─────────────────────────────────────────────────

class AdminConfig(StrictModel):
    """Admin console switches. ``allow_role_changes: false`` freezes who is an admin from the
    console (a showing where nobody should be promoted); bootstrap still creates the first."""
    allow_role_changes: bool = True


class MarketplaceIdentity(StrictModel):
    name: str
    description: str = ""
    industry: str = ""


class AuthConfig(StrictModel):
    """Public auth behaviour (self-service account creation vs application-only intake)."""

    allow_public_signup: bool = True
    #: Allow anonymous POST .../register to submit a pending application (no account yet).
    #: Independent of ``allow_public_signup`` so you can disable signup but still accept applications.
    allow_public_application: bool = True


# ── AI provider config ────────────────────────────────────────────────────

class AIConfig(StrictModel):
    enabled_providers: list[str] = ["openai"]


# ── Story Progression System (GAP-4) config ───────────────────────────────

# Standard, non-binding acknowledgment wording (integrity rule 7: it appears on the
# acknowledgment surface itself, every time — not only in a document footer).
_DEFAULT_SIGNOFF = (
    "I have read this summary and I have nothing to add or correct at this time. "
    "This is not an agreement to any terms and does not create any obligation."
)
_DEFAULT_FINAL_SIGNOFF = (
    "I have read this Deal Brief and it accurately captures our shared intent. "
    "It is a summary for our own use, not a contract."
)


class StoryProgressionConfig(StrictModel):
    """Per-vertical tuning of the deal-assembly story chain (see story-progression-system §11)."""

    #: published → stale (dormancy, never death). Days.
    acknowledgment_window_days: int = 14
    #: show "waiting on party X" to the other parties. Social-pressure lever — OFF by default.
    pending_visibility: bool = False
    #: reminder schedule after publication, in days.
    reminder_cadence_days: list[int] = [3, 7]
    #: the Content Match Story's three stages; advancing requires consent from every principal.
    disclosure_levels: list[str] = ["anonymous", "named", "deal_context"]
    #: copy key identifying the non-binding final wording (kept for manual/UI parity).
    final_wording_key: str = "brief_signoff"
    #: the non-binding wording shown on every ordinary acknowledgment.
    signoff_wording: str = _DEFAULT_SIGNOFF
    #: the non-binding wording shown on the final Deal-Brief acknowledgment.
    final_signoff_wording: str = _DEFAULT_FINAL_SIGNOFF
    #: snapshot keys treated as non-shareable (Loop-3). A protected value is redacted from a
    #: published version until its owning party consents to disclose it for that audience.
    #: Matched case-insensitively as substrings of the parameter key.
    protected_attributes: list[str] = [
        "price", "pricing", "reserve", "margin", "cost", "utilization",
        "utilisation", "budget", "floor", "discount",
    ]
    #: this market's words for each disclosure level, shown in stories, briefs and
    #: notifications (e.g. {"named": "identities revealed"}). A level not listed is
    #: shown as its own name.
    stage_labels: dict[str, str] = {}
    #: the line recorded in the story when every principal agrees to move to a level
    #: (e.g. {"named": "Both sides agreed to reveal who they are."}). Default:
    #: "Both sides agreed to move on to <stage label>."
    stage_agreed_text: dict[str, str] = {}
    #: participant types whose opening story is held for THEIR approval when someone else
    #: opens a deal with them: they read it and strike any line they don't want on the
    #: record before the other side sees it. Empty = off.
    opening_review_by: list[str] = []
    #: per participant type, the profile field whose value names a party once identities
    #: are revealed ("Organic grower PR-012"). A type not listed is named by its type name.
    #: Nothing is invented: the label is that value plus a short reference.
    party_label_fields: dict[str, str] = {}

    def stage_label(self, level: str) -> str:
        return self.stage_labels.get(level) or level.replace("_", " ")

    def agreed_text(self, level: str) -> str:
        return self.stage_agreed_text.get(level) or (
            f"Both sides agreed to move on to {self.stage_label(level)}."
        )

    @field_validator("acknowledgment_window_days")
    @classmethod
    def _validate_window(cls, v: int) -> int:
        if v < 1:
            raise ValueError("acknowledgment_window_days must be >= 1")
        return v

    @field_validator("disclosure_levels")
    @classmethod
    def _validate_levels(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("disclosure_levels must not be empty")
        return v


class DealInstrument(StrictModel):
    """A deal instrument + its Deal-Brief template (GAP-5/GAP-15).

    ``required_fields`` doubles as the ``deal_brief_template.yaml`` for this instrument:
    it documents the instrument AND defines the completeness guard that unlocks the
    final acknowledgment. An instrument with no complete template is *unfinishable*.
    """

    name: str
    label: str
    description: str = ""
    #: field keys the deal's structured snapshot must carry to be template-complete.
    required_fields: list[str] = []

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not _ROLE_SLUG_RE.match(v):
            raise ValueError(
                f"Invalid instrument name '{v}'. Use lowercase letters, numbers, '_' or '-', 2-64 chars."
            )
        return v


def _default_deal_instruments() -> list[DealInstrument]:
    """Baseline instrument vocabulary. GAP-15 requires the two loan-like instruments
    (``capacity_rental``, ``reciprocity_preference``) to exist so a demo never fails
    its own anchor story's release-gate check."""
    return [
        DealInstrument(
            name="spot_purchase",
            label="Spot Purchase",
            description="A one-off transfer of goods/services at an agreed price.",
            required_fields=["instrument", "parties", "product", "quantity", "price", "delivery_window"],
        ),
        DealInstrument(
            name="capacity_rental",
            label="Capacity Rental",
            description="Time-boxed rental of productive capacity, operator optionally included "
            "(closer to a soccer loan than a commodity transaction).",
            required_fields=[
                "instrument",
                "parties",
                "scope",
                "rate",
                "delivery_window",
                "operator_included",
                "facilitator_confirmations",
            ],
        ),
        DealInstrument(
            name="reciprocity_preference",
            label="Reciprocity Preference",
            description="A registered, non-binding preference to reciprocate capacity/work in future.",
            required_fields=["instrument", "parties", "scope", "reciprocity_terms"],
        ),
    ]


# ── Participant privacy, media, showcase walk ────────────────────────────

class HidingRule(StrictModel):
    """Participants of type ``who`` may hide by name from profiles of ``from_types`` (those see
    nothing of them: not in matches, browse, search, the profile page or its media), and, when
    ``browse`` is true, from browse and search entirely (matching may still propose them)."""
    who: str
    from_types: list[str] = []
    browse: bool = True


class InterestRule(StrictModel):
    """``sender`` participants may tell a ``receiver`` profile they are interested without
    writing first or being named; the receiver is notified once."""
    sender: str
    receiver: str


class PrivacyConfig(StrictModel):
    hiding: list[HidingRule] = []
    interest: list[InterestRule] = []


class MediaKind(StrictModel):
    """One kind of photo or file a participant type can attach to its profile. Stored as an
    upload under the kind's ``name`` (never as a profile field), so it can't reach discovery,
    matching or an AI summary.

    ``shown``: ``any`` (any logged-in user who may see the profile), ``after_opt_in`` (the two
    have an accepted conversation or share a deal) or ``after_reveal`` (they share a deal past
    its anonymous stage). ``role``: ``avatar`` (the one picture shown beside the profile),
    ``gallery`` or ``document``."""
    name: str
    label: str | None = None
    kind: Literal["image", "document"] = "image"
    role: Literal["avatar", "gallery", "document"] = "gallery"
    max: int = Field(default=1, ge=1, le=50)
    shown: Literal["any", "after_opt_in", "after_reveal"] = "any"


class GuidedWalkSlip(StrictModel):
    """"Time passes" in the guided walk: the target's ``field`` (a date range) moves by ``days``
    and the pair is re-scored; ``slot`` names the score shown before and after."""
    field: str
    days: int = Field(default=60, ge=1, le=365)
    slot: str | None = None


class GuidedWalkConfig(StrictModel):
    """The fixed pair a guided demo walks through, chosen the same way every time: the
    highest-scoring (searcher, target) pair among synthetic profiles that a confirmed route
    lets through a rule (``gate``; default any rule set for every searcher)."""
    searcher_type: str
    target_type: str
    gate: str | None = None
    slip: GuidedWalkSlip | None = None


class ShowcaseConfig(StrictModel):
    """Mode-1 showcase tuning. ``questions`` maps a participant type to curated "Ask about
    this" questions precomputed for it (a type with none uses the generic templates)."""
    questions: dict[str, list[str]] = {}
    guided_walk: GuidedWalkConfig | None = None


# ── Root config ──────────────────────────────────────────────────────────

class MarketplaceConfig(StrictModel):
    marketplace: MarketplaceIdentity
    participant_types: list[ParticipantType]
    profile_schemas: dict[str, ProfileSchema]
    onboarding: dict[str, OnboardingConfig]
    communication: CommunicationConfig
    discovery: DiscoveryConfig
    ai: AIConfig = AIConfig()
    auth: AuthConfig = AuthConfig()
    # Deal-assembly layer (optional; sensible defaults so existing configs keep working).
    story_progression: StoryProgressionConfig = StoryProgressionConfig()
    deal_instruments: list[DealInstrument] = []
    admin: AdminConfig = AdminConfig()
    privacy: PrivacyConfig = PrivacyConfig()
    #: per participant type, the photos and files its profiles can carry
    media: dict[str, list[MediaKind]] = {}
    showcase: ShowcaseConfig = ShowcaseConfig()

    # ── helpers ───────────────────────────────────────────────────────
    def get_type(self, slug: str) -> ParticipantType | None:
        for pt in self.participant_types:
            if pt.slug == slug:
                return pt
        return None

    def type_slugs(self) -> list[str]:
        return [pt.slug for pt in self.participant_types]

    def instruments(self) -> list[DealInstrument]:
        """Configured deal instruments, or the baseline vocabulary (incl. the GAP-15
        loan-like instruments) when the vertical config omits the block."""
        return self.deal_instruments or _default_deal_instruments()

    def get_instrument(self, name: str) -> DealInstrument | None:
        for inst in self.instruments():
            if inst.name == name:
                return inst
        return None

    # ── cross-validation ─────────────────────────────────────────────
    @model_validator(mode="after")
    def cross_validate(self) -> "MarketplaceConfig":
        slug_list = self.type_slugs()
        slugs = set(slug_list)

        # Need at least 2 participant types (a market needs both sides of an exchange).
        # Upper bound relaxes the original MVP cap of 3 (ROADMAP "Conflict C3", option A):
        # multiple types may share a role kind, e.g. several distinct facilitators
        # (inspector, carrier, financier). Matching, permissions, communication, and both
        # compilers iterate types generically, so any count in range works.
        if len(self.participant_types) < 2:
            raise ValueError("At least 2 participant types required")
        if len(self.participant_types) > MAX_PARTICIPANT_TYPES:
            raise ValueError(f"Maximum {MAX_PARTICIPANT_TYPES} participant types")

        if len(slugs) != len(slug_list):
            duplicate_slugs = sorted({slug for slug in slug_list if slug_list.count(slug) > 1})
            duplicates = ", ".join(duplicate_slugs)
            raise ValueError(f"Duplicate participant slug(s) are not allowed: {duplicates}")

        for slug in slug_list:
            if not _ROLE_SLUG_RE.match(slug):
                raise ValueError(
                    f"Invalid participant slug '{slug}'. Use lowercase letters, numbers, '_' or '-', 2-64 chars."
                )
            if slug in _RESERVED_ROLE_SLUGS:
                raise ValueError(
                    f"Participant slug '{slug}' is reserved and cannot be used for generated role aliases."
                )

        # Profile schemas must exist for every participant type
        for slug in slugs:
            if slug not in self.profile_schemas:
                raise ValueError(f"Missing profile schema for participant type '{slug}'")

        # Onboarding config must exist for every participant type
        for slug in slugs:
            if slug not in self.onboarding:
                raise ValueError(f"Missing onboarding config for participant type '{slug}'")

        # Conversation rules must reference valid type slugs
        for rule in self.communication.conversation_rules:
            if rule.initiator not in slugs:
                raise ValueError(
                    f"Conversation rule references unknown initiator type '{rule.initiator}'"
                )
            if rule.receiver not in slugs:
                raise ValueError(
                    f"Conversation rule references unknown receiver type '{rule.receiver}'"
                )

        # At least one type must can_search
        if not any(pt.permissions.can_search for pt in self.participant_types):
            raise ValueError("At least one participant type must have can_search=true")

        # At least one type must be visible_in_search
        if not any(pt.permissions.visible_in_search for pt in self.participant_types):
            raise ValueError("At least one participant type must have visible_in_search=true")

        # Searchable types in discovery must reference valid slugs
        for st in self.discovery.searchable_types:
            if st not in slugs:
                raise ValueError(f"Discovery searchable_types references unknown type '{st}'")
            pt = self.get_type(st)
            if pt and not pt.permissions.visible_in_search:
                raise ValueError(
                    f"Discovery searchable_type '{st}' must have visible_in_search=true"
                )

        # Filter fields must exist in at least one profile schema
        all_field_names = set()
        for schema in self.profile_schemas.values():
            for f in schema.all_fields:
                all_field_names.add(f.name)
        for ff in self.discovery.filter_fields:
            if ff not in all_field_names:
                raise ValueError(f"Discovery filter_field '{ff}' not found in any profile schema")

        # Matching config: per_target keys must be valid slugs; slot/gate fields must exist.
        matching = self.discovery.matching
        for tgt in matching.per_target:
            if tgt not in slugs:
                raise ValueError(f"Discovery matching per_target references unknown type '{tgt}'")
        for mp in [matching.default, *matching.per_target.values()]:
            if mp is None:
                continue
            for slot in mp.slots:
                for fld in slot.fields:
                    if fld not in all_field_names:
                        raise ValueError(
                            f"Matching slot '{slot.name}' references unknown field '{fld}'"
                        )
            for gate in mp.hard_gates:
                if gate.field not in all_field_names:
                    raise ValueError(
                        f"Matching hard_gate '{gate.name}' references unknown field '{gate.field}'"
                    )
                if gate.value_field and gate.value_field not in all_field_names:
                    raise ValueError(
                        f"Matching hard_gate '{gate.name}' references unknown value_field "
                        f"'{gate.value_field}'"
                    )
            for blocker in mp.blocker_screen:
                if blocker.field not in all_field_names:
                    raise ValueError(
                        f"Matching blocker_screen rule '{blocker.name}' references unknown field "
                        f"'{blocker.field}'"
                    )
            for modifier in mp.modifiers:
                if modifier.field not in all_field_names:
                    raise ValueError(
                        f"Matching modifier '{modifier.name}' references unknown field "
                        f"'{modifier.field}'"
                    )

        for t, flds in self.communication.summary_fields.items():
            if t not in slugs:
                raise ValueError(f"communication.summary_fields: unknown participant type '{t}'")
            summary_schema = self.profile_schemas.get(t)
            for fld in flds:
                fd = summary_schema.get_field(fld) if summary_schema else None
                if fd is None:
                    raise ValueError(f"communication.summary_fields: '{fld}' is not a field of '{t}'")
                if fd.visibility == "private":
                    raise ValueError(
                        f"communication.summary_fields: '{fld}' is private, so it can't be shown "
                        "to the other person"
                    )

        sp = self.story_progression
        for level in [*sp.stage_labels, *sp.stage_agreed_text]:
            if level not in sp.disclosure_levels:
                raise ValueError(
                    f"story_progression names unknown disclosure level '{level}' "
                    f"(levels: {', '.join(sp.disclosure_levels)})"
                )
        for t in sp.opening_review_by:
            if t not in slugs:
                raise ValueError(f"story_progression.opening_review_by: unknown participant type '{t}'")
        for t, fld in sp.party_label_fields.items():
            if t not in slugs:
                raise ValueError(f"story_progression.party_label_fields: unknown participant type '{t}'")
            label_schema = self.profile_schemas.get(t)
            if label_schema is None or label_schema.get_field(fld) is None:
                raise ValueError(
                    f"story_progression.party_label_fields: '{fld}' is not a field of '{t}'"
                )

        self._validate_market_features(slugs)
        return self

    def _field_of(self, type_slug: str, name: str) -> FieldDefinition | None:
        schema = self.profile_schemas.get(type_slug)
        return schema.get_field(name) if schema else None

    def _any_field(self, name: str) -> FieldDefinition | None:
        return next((f for t in self.profile_schemas for f in [self._field_of(t, name)] if f), None)

    def _validate_market_features(self, slugs: set[str]) -> None:
        """Plain-words search, hiding, media, reachability and the guided walk name types and
        fields; a typo would otherwise switch a feature off silently."""
        pq = self.discovery.plain_query
        for fname, words in pq.synonyms.items():
            fd = self._any_field(fname)
            if fd is None:
                raise ValueError(f"discovery.plain_query.synonyms: unknown field '{fname}'")
            if fd.visibility == "private":
                raise ValueError(f"discovery.plain_query.synonyms: '{fname}' is private and can't be searched")
            if fd.options:
                for phrase, value in words.items():
                    for v in value if isinstance(value, list) else [value]:
                        if v not in fd.options:
                            raise ValueError(
                                f"discovery.plain_query.synonyms: '{phrase}' maps to '{v}', "
                                f"which is not an option of '{fname}'"
                            )
        for num in pq.numbers:
            fd = self._any_field(num.field)
            if fd is None or fd.type != "number":
                raise ValueError(f"discovery.plain_query.numbers: '{num.field}' is not a number field")
        for fname in pq.fields or []:
            if self._any_field(fname) is None:
                raise ValueError(f"discovery.plain_query.fields: unknown field '{fname}'")

        for rule in self.privacy.hiding:
            for t in [rule.who, *rule.from_types]:
                if t not in slugs:
                    raise ValueError(f"privacy.hiding: unknown participant type '{t}'")
        for irule in self.privacy.interest:
            for t in (irule.sender, irule.receiver):
                if t not in slugs:
                    raise ValueError(f"privacy.interest: unknown participant type '{t}'")

        seen: set[str] = set()
        for t, kinds in self.media.items():
            if t not in slugs:
                raise ValueError(f"media: unknown participant type '{t}'")
            avatars = [k for k in kinds if k.role == "avatar"]
            if len(avatars) > 1:
                raise ValueError(f"media.{t}: only one kind can be the avatar")
            for k in kinds:
                if not _ROLE_SLUG_RE.match(k.name):
                    raise ValueError(f"media.{t}: invalid kind name '{k.name}'")
                if k.name in seen or k.name in _RESERVED_FILE_CATEGORIES:
                    raise ValueError(f"media: kind name '{k.name}' is already used")
                seen.add(k.name)
                if k.role in ("avatar", "gallery") and k.kind != "image":
                    raise ValueError(f"media.{t}.{k.name}: an {k.role} must be an image")
                if k.role == "avatar" and k.max != 1:
                    raise ValueError(f"media.{t}.{k.name}: an avatar holds one picture (max: 1)")

        profiles = [self.discovery.matching.default, *self.discovery.matching.per_target.values()]
        for mp in profiles:
            for slot in (mp.slots if mp else []):
                if slot.comparator != "reachability" or slot.reach is None:
                    continue
                reach_rules: list[ReachWay | ReachFactor] = [*slot.reach.ways, *slot.reach.factors]
                for reach_rule in reach_rules:
                    for cond in _flatten_condition(reach_rule.when):
                        for key in ("field", "value_field"):
                            name = cond.get(key)
                            if name and self._any_field(name) is None:
                                raise ValueError(
                                    f"matching slot '{slot.name}': reach condition names unknown field '{name}'"
                                )
                        if not cond.get("field"):
                            raise ValueError(f"matching slot '{slot.name}': each reach condition needs a field")

        walk = self.showcase.guided_walk
        if walk is not None:
            for t in (walk.searcher_type, walk.target_type):
                if t not in slugs:
                    raise ValueError(f"showcase.guided_walk: unknown participant type '{t}'")
            if walk.slip is not None:
                fd = self._field_of(walk.target_type, walk.slip.field)
                if fd is None or fd.type != "date_range":
                    raise ValueError(
                        f"showcase.guided_walk.slip: '{walk.slip.field}' is not a date_range field "
                        f"of '{walk.target_type}'"
                    )
        for t in self.showcase.questions:
            if t not in slugs:
                raise ValueError(f"showcase.questions: unknown participant type '{t}'")


def _flatten_condition(cond: dict[str, Any]) -> list[dict[str, Any]]:
    """The leaf predicates of a route-style condition (``all`` nests them)."""
    if cond.get("all") is not None:
        return [leaf for sub in cond.get("all") or [] for leaf in _flatten_condition(sub)]
    return [cond]


# File categories the files module already uses; a media kind can't take one of their names.
_RESERVED_FILE_CATEGORIES = {"onboarding", "profile", "general", "evidence", "document"}


def load_marketplace_config(path: str | Path) -> MarketplaceConfig:
    """Load and validate a marketplace YAML config file."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Marketplace config not found: {path}")
    raw: dict[str, Any] = yaml.safe_load(path.read_text())
    return MarketplaceConfig(**raw)


# ── Module-level singleton (set during app startup) ──────────────────────

_config: MarketplaceConfig | None = None


def get_marketplace_config() -> MarketplaceConfig:
    if _config is None:
        raise RuntimeError("Marketplace config not loaded. Call load_marketplace_config first.")
    return _config


def set_marketplace_config(cfg: MarketplaceConfig) -> None:
    global _config
    _config = cfg
