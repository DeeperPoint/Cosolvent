"""Read a plain-words search ("barley growers in Canada, 500+ tonnes") into exact conditions on
profile fields, for any marketplace.

The vocabulary comes from the config, never from code:

  - every option of a visible ``select`` / ``multi_select`` field names itself: its stored value,
    and the same with underscores read as spaces ("plumber_pipefitter" = "plumber pipefitter").
    A short option (three characters or fewer, e.g. a region code "ON") counts only when typed
    exactly as stored, so the code "ON" is a place and the word "on" is just a word;
  - ``discovery.plain_query.synonyms`` adds other words per field (plurals, local names,
    abbreviations), each mapped to one stored value or several;
  - ``discovery.plain_query.numbers`` reads "<n>+ <unit>", "at least <n> <unit>", "under <n>
    <unit>" into a minimum or maximum on a number field.

Only fields the searcher may already see are ever used: a condition is dropped unless its field
is in ``allowed_fields`` (the caller passes the non-private fields visible to this viewer), so a
private field can never be searched, even by a word that happens to name one of its values.

Words that don't map to a field are kept as leftover text, which the caller uses for ranking only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.core.marketplace_config import MarketplaceConfig

STOPWORDS = {
    "a", "an", "and", "the", "in", "with", "who", "is", "are", "of", "for", "to", "at", "or", "on",
    "from", "has", "have", "having", "least", "more", "than", "over", "plus", "under", "less",
    "willing", "ok", "okay", "someone", "people", "person", "looking", "need", "needs", "want",
    "find", "me", "any", "able", "can", "do", "does", "who's", "i", "we", "some", "that", "which",
}
SHORT_CODE_MAX = 3


@dataclass
class Condition:
    field: str
    op: str  # "in" (value is one of), "has" (list field holds any of), "gte", "lte"
    values: list[Any]
    label: str  # how the search box read it, shown back to the searcher


@dataclass
class Reading:
    conditions: list[Condition] = field(default_factory=list)
    leftover: str = ""

    def understood(self) -> list[str]:
        return [c.label for c in self.conditions]


@dataclass
class _Term:
    phrase: str
    field: str
    values: list[str]
    exact_case: bool = False


def _readable(value: Any) -> str:
    return str(value).replace("_", " ")


def _vocabulary(config: MarketplaceConfig, type_slug: str, allowed_fields: set[str]) -> list[_Term]:
    """Every phrase that names a value of an allowed field: configured synonyms first, then
    the select options. A phrase already taken by an earlier field is not reused."""
    schema = config.profile_schemas.get(type_slug)
    if schema is None:
        return []
    pq = config.discovery.plain_query
    selects = {
        f.name: f for f in schema.all_fields
        if f.type in ("select", "multi_select") and f.name in allowed_fields
        and (pq.fields is None or f.name in pq.fields)
    }
    terms: list[_Term] = []
    seen: set[tuple[str, bool]] = set()

    def add(phrase: str, fname: str, values: list[str], exact_case: bool = False) -> None:
        key = (phrase if exact_case else phrase.lower(), exact_case)
        if not phrase.strip() or key in seen:
            return
        seen.add(key)
        terms.append(_Term(key[0], fname, values, exact_case))

    for fname, words in pq.synonyms.items():
        if fname not in allowed_fields:
            continue
        for phrase, value in words.items():
            add(phrase, fname, [str(v) for v in value] if isinstance(value, list) else [str(value)])
    for fname, fdef in selects.items():
        for opt in fdef.options or []:
            if len(opt) <= SHORT_CODE_MAX:
                if opt.isupper():
                    add(opt, fname, [opt], exact_case=True)
                continue
            add(opt, fname, [opt])
            add(_readable(opt), fname, [opt])
    return terms


def _pattern(phrase: str) -> str:
    return r"(?<![\w-])" + re.escape(phrase) + r"(?![\w-])"


def _read_numbers(config: MarketplaceConfig, text: str, allowed_fields: set[str],
                  reading: Reading) -> str:
    for num in config.discovery.plain_query.numbers:
        if num.field not in allowed_fields or not num.units:
            continue
        units = "|".join(re.escape(u.lower()) for u in sorted(num.units, key=len, reverse=True))
        unit = rf"\s*(?:{units})\b"
        # "1,500" is one number, not a "1" followed by "500".
        n = r"((?<!\d)\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
        # A negated limit points the other way: "no more than 5" is a maximum.
        neg = r"\b(?:no|not)\s+"
        plain = r"(?<!\bno\s)(?<!\bnot\s)"
        patterns = [
            (rf"(?:at least|{plain}(?:over|more than)|minimum(?: of)?|min\.?"
             rf"|{neg}(?:under|less than|fewer than))\s*{n}\s*\+?{unit}", "gte"),
            (rf"{n}\s*\+{unit}", "gte"),
            (rf"(?:{plain}(?:under|less than|fewer than)|at most|up to|maximum(?: of)?|max\.?"
             rf"|{neg}(?:over|more than))\s*{n}{unit}", "lte"),
            (rf"{n}{unit}\s*(?:or more|and up)", "gte"),
            (rf"{n}{unit}", "gte"),
        ]
        for pat, op in patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                value = float(m.group(1).replace(",", ""))
                word = num.label or num.units[0]
                reading.conditions.append(Condition(
                    num.field, op, [value], f"{'at least' if op == 'gte' else 'at most'} {value:.15g} {word}"
                ))
                text = text[: m.start()] + " " + text[m.end():]
                break
    return text


def interpret(config: MarketplaceConfig, type_slug: str, query: str, allowed_fields: set[str]) -> Reading:
    """``allowed_fields``: the fields this searcher may filter on (non-private, visible to them)."""
    reading = Reading()
    if not query or not query.strip() or not config.discovery.plain_query.enabled:
        return reading
    schema = config.profile_schemas.get(type_slug)
    if schema is None:
        return reading
    # One case-preserved copy of the query: phrases match without regard to case, except
    # short codes, which must be typed as stored. Each match is cut out so its words are
    # not read twice and don't end up in the leftover text.
    text = _read_numbers(config, " " + query + " ", allowed_fields, reading)

    found: dict[str, list[str]] = {}
    for term in sorted(_vocabulary(config, type_slug, allowed_fields), key=lambda t: len(t.phrase), reverse=True):
        flags = 0 if term.exact_case else re.IGNORECASE
        pat = _pattern(term.phrase)
        if not re.search(pat, text, flags):
            continue
        text = re.sub(pat, " ", text, flags=flags)
        bucket = found.setdefault(term.field, [])
        bucket.extend(v for v in term.values if v not in bucket)

    labels = {f.name: f.label for f in schema.all_fields}
    types = {f.name: f.type for f in schema.all_fields}
    for fname, values in found.items():
        values = sorted(values)
        op = "has" if types.get(fname) == "multi_select" else "in"
        joined = (", " if op == "has" else " or ").join(_readable(v) for v in values)
        reading.conditions.append(Condition(fname, op, values, f"{labels.get(fname, fname)}: {joined}"))

    stop = STOPWORDS | {w.lower() for w in config.discovery.plain_query.stopwords}
    words = [w for w in re.findall(r"[a-z0-9'+-]+", text.lower()) if w not in stop and not w.isdigit()]
    reading.leftover = " ".join(words)
    return reading


def matches(fields: dict[str, Any], conditions: list[Condition]) -> bool:
    """Does a profile meet every condition? A missing value never meets one."""
    for c in conditions:
        v = fields.get(c.field)
        if v is None or v == "" or v == []:
            return False
        if c.op == "in":
            have = v if isinstance(v, list) else [v]
            if not any(str(x) in [str(y) for y in c.values] for x in have):
                return False
        elif c.op == "has":
            have = [str(x) for x in (v if isinstance(v, list) else [v])]
            if not any(str(x) in have for x in c.values):
                return False
        elif c.op in ("gte", "lte"):
            try:
                n = float(v)
            except (TypeError, ValueError):
                return False
            if (c.op == "gte" and n < c.values[0]) or (c.op == "lte" and n > c.values[0]):
                return False
    return True
