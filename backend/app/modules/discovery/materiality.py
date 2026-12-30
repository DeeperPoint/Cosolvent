"""Which profile field changes can move a match, derived from the config.

WHY THIS IS DERIVED AND NOT CURATED

Re-matching on a profile edit needs to know which edits matter. The obvious
implementation is a list of field names somebody maintains. That list would be a
hand-copy of something the marketplace config already states precisely: a
``MatchSlot`` names the fields it compares, a ``HardGate`` names the field it
tests, a ``BlockerRule`` names the field it screens on, a ``ScoreModifier`` names
the field it rewards, and ``searchable`` marks the fields whose text becomes the
embedding. Everything that can move a score is already declared by name.

A hand-copy of a declaration is a second place to remember. Add a slot to
marketplace.yaml six months from now and a curated list silently stops covering
it: matches quietly stop refreshing and nothing fails. Deriving the set means the
new slot is covered the moment the config loads.

OVER-APPROXIMATION IS THE SAFE DIRECTION

The set is a union across every match profile, not just the one for a particular
target type, because the same profile is scored in two roles -- as the candidate
an interest is looking for, and as the searcher whose own fields feed slot
comparators, ``value_field`` gates and reach conditions. Separating the roles
would be more precise and would fail closed in the wrong direction: a field left
out of the set is a match that never refreshes, while a field wrongly left in
costs one extra scoring pass. So the union is deliberate.

WHAT A "NOT MATERIAL" VERDICT IS ALLOWED TO DO

Suppress the *immediate* re-match, and nothing else. The sweep selects candidates
by ``profiles.updated_at``, which every edit bumps whatever it touched, so an edit
this module calls immaterial is still re-examined on the next tick. That is what
makes the over-approximation argument above a cost argument rather than a
correctness one, and it is why an interest's ``criteria`` keys -- which may name a
field no match profile scores -- do not have to be queried here: the backstop
covers them within a tick without a database read in the request path.
"""

from __future__ import annotations

from typing import Any

from app.core.marketplace_config import MarketplaceConfig


def _fields_in_condition(when: Any) -> set[str]:
    """Field names inside a route-style condition, including nested ``all`` arms.

    ``ReachWay.when`` and ``ReachFactor.when`` are free-form condition dicts that
    can nest. Walking them is the part a hand-maintained list would miss first.
    """
    found: set[str] = set()
    if isinstance(when, dict):
        for key in ("field", "value_field"):
            value = when.get(key)
            if isinstance(value, str) and value:
                found.add(value)
        for arm in when.get("all") or []:
            found |= _fields_in_condition(arm)
        for arm in when.get("any") or []:
            found |= _fields_in_condition(arm)
    elif isinstance(when, list):
        for arm in when:
            found |= _fields_in_condition(arm)
    return found


def material_fields(config: MarketplaceConfig, type_slug: str) -> frozenset[str]:
    """Every field name that can move a score for a profile of ``type_slug``."""
    names: set[str] = set()

    matching = config.discovery.matching
    for match_profile in [matching.default, *matching.per_target.values()]:
        if match_profile is None:
            continue
        for slot in match_profile.slots:
            names.update(slot.fields)
            if slot.reach is not None:
                for way in slot.reach.ways:
                    names |= _fields_in_condition(way.when)
                for factor in slot.reach.factors:
                    names |= _fields_in_condition(factor.when)
        for gate in match_profile.hard_gates:
            names.add(gate.field)
            if gate.value_field:
                names.add(gate.value_field)
        for rule in match_profile.blocker_screen:
            names.add(rule.field)
        for modifier in match_profile.modifiers:
            names.add(modifier.field)

    # The legacy blend, used where a target type declares no match profile.
    names.update(config.discovery.filter_fields)

    # Searchable fields are the literal text index_profile embeds, so a change to
    # one moves the vector component of every pair this profile appears in.
    schema = config.profile_schemas.get(type_slug)
    if schema is not None:
        names.update(f.name for f in schema.all_fields if f.searchable)

    return frozenset(names)


def material_changes(
    config: MarketplaceConfig,
    type_slug: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> frozenset[str]:
    """The material field names whose value actually changed between two versions.

    ``before`` of None means a profile that did not exist or was not discoverable
    before, so every material field it holds counts as changed: a new arrival must
    never be mistaken for an immaterial edit.
    """
    after = after or {}
    material = material_fields(config, type_slug)
    if before is None:
        return frozenset(k for k in after if k in material)
    return frozenset(
        name for name in material if _normalise(before.get(name)) != _normalise(after.get(name))
    )


def _normalise(value: Any) -> Any:
    """Compare values without calling a cosmetic rewrite a change.

    A list reordered by the editor, or whitespace added around a value, does not
    move any comparator: ``jaccard`` reads lists as sets and every other
    comparator reads scalars. Treating those as changes would re-run the whole
    matcher for a profile that scores identically. Empty, missing and blank are
    one state for the same reason -- ``present`` and the overlap helpers all read
    them alike.
    """
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, list):
        if not value:
            return None
        try:
            return tuple(sorted(_normalise(v) for v in value))  # type: ignore[type-var]
        except TypeError:
            return tuple(str(_normalise(v)) for v in value)
    if isinstance(value, dict):
        if not value:
            return None
        return tuple(sorted((str(k), str(_normalise(v))) for k, v in value.items()))
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return value
