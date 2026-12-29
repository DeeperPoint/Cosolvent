"""Which field changes are material, derived from the marketplace config.

The point of these is that the derivation stays honest as the config grows. Each
declaration site that can name a field -- slot, gate, blocker, modifier, nested
reach condition, searchable flag, legacy filter list -- gets a test, so adding a
seventh kind of declaration without teaching materiality.py about it fails here
rather than quietly causing matches to stop refreshing.
"""

from __future__ import annotations

from pathlib import Path

from app.core.marketplace_config import (
    BlockerRule,
    HardGate,
    MarketplaceConfig,
    MatchingConfig,
    MatchProfile,
    MatchSlot,
    ReachFactor,
    ReachRules,
    ReachWay,
    ScoreModifier,
    load_marketplace_config,
)
from app.modules.discovery.materiality import (
    material_changes,
    material_fields,
)

FIXTURES = Path(__file__).parent.parent / "test_config"


def _config(profile: MatchProfile | None = None) -> MarketplaceConfig:
    cfg = load_marketplace_config(FIXTURES / "agriculture.yaml")
    if profile is not None:
        cfg.discovery.matching = MatchingConfig(default=profile)
    return cfg


def _slots(*names: str, weight: float = 1.0) -> list[MatchSlot]:
    return [MatchSlot(name=f"s{i}", fields=[n], weight=weight if i == 0 else 0.0)
            for i, n in enumerate(names)]


# ── every declaration site that can name a field ─────────────────────────────


def test_slot_fields_are_material():
    cfg = _config(MatchProfile(vector_weight=0.0, slots=_slots("tonnage", "grade")))
    assert {"tonnage", "grade"} <= material_fields(cfg, "producer")


def test_gate_field_and_value_field_are_both_material():
    """``value_field`` is read from the *searching* profile, so an edit to it
    changes the rule itself, not the thing being tested against the rule."""
    cfg = _config(MatchProfile(
        vector_weight=1.0,
        hard_gates=[HardGate(
            name="certs", field="certifications", op="covers",
            value_field="required_certifications",
        )],
    ))
    material = material_fields(cfg, "producer")
    assert "certifications" in material
    assert "required_certifications" in material


def test_blocker_screen_field_is_material():
    cfg = _config(MatchProfile(
        vector_weight=1.0,
        blocker_screen=[BlockerRule(name="screen", field="undisclosed_record")],
    ))
    assert "undisclosed_record" in material_fields(cfg, "producer")


def test_modifier_field_is_material():
    cfg = _config(MatchProfile(
        vector_weight=1.0,
        modifiers=[ScoreModifier(name="bonus", field="audit_report", max_bonus=0.1)],
    ))
    assert "audit_report" in material_fields(cfg, "producer")


def test_nested_reach_conditions_are_material():
    """``ReachWay.when`` is a free-form condition dict that nests through ``all``.

    This is the case a hand-maintained list of material fields would miss first,
    because the field name is buried two levels inside a slot's configuration
    rather than sitting in its ``fields`` list.
    """
    cfg = _config(MatchProfile(
        vector_weight=0.0,
        slots=[MatchSlot(
            name="reach", fields=["region"], comparator="reachability", weight=1.0,
            reach=ReachRules(
                ways=[ReachWay(score=0.8, when={"all": [
                    {"field": "will_collect", "op": "equals", "value": True},
                    {"field": "transport_mode", "op": "in", "value": ["truck"]},
                ]})],
                factors=[ReachFactor(factor=0.5, when={
                    "field": "refrigerated", "op": "equals", "value_field": "needs_cold_chain",
                })],
            ),
        )],
    ))
    material = material_fields(cfg, "producer")
    assert {"region", "will_collect", "transport_mode", "refrigerated",
            "needs_cold_chain"} <= material


def test_searchable_fields_are_material():
    """They are literally the text index_profile embeds, so editing one moves the
    vector component of every pair the profile appears in."""
    material = material_fields(_config(), "producer")
    assert {"farm_name", "country", "primary_crops", "description",
            "annual_production"} <= material


def test_legacy_filter_fields_are_material():
    """The no-match-profile blend scores on these, so they matter even where the
    marketplace declares no slots at all."""
    cfg = _config()
    assert cfg.discovery.matching.profile_for("buyer") is None
    assert set(cfg.discovery.filter_fields) <= material_fields(cfg, "producer")


def test_per_target_profiles_are_unioned_not_just_the_default():
    """A profile is scored in both roles, so the set spans every match profile."""
    cfg = _config()
    cfg.discovery.matching = MatchingConfig(
        default=MatchProfile(vector_weight=0.0, slots=_slots("default_only")),
        per_target={"buyer": MatchProfile(vector_weight=0.0, slots=_slots("buyer_only"))},
    )
    material = material_fields(cfg, "producer")
    assert "default_only" in material
    assert "buyer_only" in material


def test_a_field_no_scorer_reads_is_not_material():
    assert "internal_note" not in material_fields(_config(), "producer")


# ── diffing two versions ─────────────────────────────────────────────────────


def test_a_change_to_an_unscored_field_is_immaterial():
    cfg = _config()
    before = {"country": "Canada", "internal_note": "call back Tuesday"}
    after = {"country": "Canada", "internal_note": "called, left a message"}
    assert material_changes(cfg, "producer", before, after) == frozenset()


def test_a_change_to_a_scored_field_is_material():
    cfg = _config()
    changed = material_changes(
        cfg, "producer", {"country": "Canada"}, {"country": "Kenya"}
    )
    assert changed == frozenset({"country"})


def test_a_reordered_list_is_not_a_change():
    """jaccard reads lists as sets, so order cannot move a score. Treating a
    reorder as a change would re-run the matcher for an identical profile."""
    cfg = _config()
    before = {"primary_crops": ["Wheat", "Barley"]}
    after = {"primary_crops": ["Barley", "Wheat"]}
    assert material_changes(cfg, "producer", before, after) == frozenset()


def test_added_whitespace_is_not_a_change():
    cfg = _config()
    before = {"country": "Canada"}
    after = {"country": "  Canada  "}
    assert material_changes(cfg, "producer", before, after) == frozenset()


def test_blank_empty_and_missing_are_one_state():
    """``present`` gates and the overlap helpers read all three alike, so moving
    between them cannot change a verdict."""
    cfg = _config()
    assert material_changes(cfg, "producer", {"country": ""}, {}) == frozenset()
    assert material_changes(cfg, "producer", {"primary_crops": []}, {}) == frozenset()
    assert material_changes(cfg, "producer", {"country": "   "}, {"country": None}) == frozenset()


def test_a_genuinely_new_value_in_a_list_is_a_change():
    cfg = _config()
    changed = material_changes(
        cfg, "producer",
        {"primary_crops": ["Wheat"]},
        {"primary_crops": ["Wheat", "Canola"]},
    )
    assert changed == frozenset({"primary_crops"})


def test_numeric_string_and_number_are_the_same_value():
    """The comparators coerce, so "100" and 100 score identically."""
    cfg = _config()
    assert material_changes(
        cfg, "producer", {"annual_production": 100}, {"annual_production": 100.0}
    ) == frozenset()


def test_no_previous_version_counts_every_material_field_as_changed():
    """A new arrival must never be mistaken for an immaterial edit."""
    cfg = _config()
    changed = material_changes(
        cfg, "producer", None, {"country": "Canada", "internal_note": "x"}
    )
    assert changed == frozenset({"country"})


def test_an_empty_new_profile_has_no_material_changes():
    assert material_changes(_config(), "producer", None, {}) == frozenset()


def test_an_unknown_participant_type_still_returns_the_config_fields():
    """An unknown slug has no schema, so there are no searchable fields to add --
    but the match-profile and filter-field names still apply."""
    material = material_fields(_config(), "no-such-type")
    assert set(_config().discovery.filter_fields) <= material
