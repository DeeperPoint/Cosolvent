"""Step 10 of the demo port: plain-words search, hiding controls, profile media, the
reachability comparator and the guided walk, all read from marketplace.yaml. Every feature is
exercised on the neutral agriculture fixture and, where it matters, on a second market (talent)
with no code change."""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from app.core.config import settings
from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.core.marketplace_config import MarketplaceConfig
from app.modules.discovery import plain_query
from app.modules.discovery.matching import reach_score
from app.modules.files import media
from app.modules.profiles import privacy
from app.modules.showcase import walk

FIXTURES = Path(__file__).resolve().parents[1] / "test_config"
AGRI = yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())
TALENT = yaml.safe_load((FIXTURES / "talent.yaml").read_text())

REGION = {"name": "region", "label": "Region", "type": "select", "options": ["ON", "BC", "Prairies"],
          "visibility": "public", "searchable": True}
DELIVERS = {"name": "delivers", "label": "Delivers", "type": "select", "options": ["yes", "no"],
            "visibility": "public"}
SECRET_GRADE = {"name": "secret_grade", "label": "Secret grade", "type": "select", "options": ["Premium", "Standard"],
                "visibility": "private"}
SEASON = {"name": "season", "label": "Season", "type": "date_range", "visibility": "public"}
BUYER_REGION = {"name": "region", "label": "Region", "type": "select", "options": ["ON", "BC", "Prairies"],
                "visibility": "public"}
COLLECTS = {"name": "collects", "label": "Collects", "type": "select", "options": ["yes", "no"], "visibility": "public"}
COLD = {"name": "needs_cold_chain", "label": "Needs cold chain", "type": "select", "options": ["yes", "no"],
        "visibility": "public"}


def agri(**extra) -> MarketplaceConfig:
    raw = copy.deepcopy(AGRI)
    raw["profile_schemas"]["producer"]["sections"][0]["fields"] += [REGION, DELIVERS, SECRET_GRADE, SEASON]
    raw["profile_schemas"]["buyer"]["sections"][0]["fields"] += [BUYER_REGION, COLLECTS, COLD]
    for key, value in extra.items():
        if key == "plain_query":
            raw["discovery"]["plain_query"] = value
        elif key == "matching":
            raw["discovery"]["matching"] = value
        else:
            raw[key] = value
    return MarketplaceConfig(**raw)


@pytest.fixture
def mode(monkeypatch):
    return lambda value: monkeypatch.setattr(settings, "demo_mode", value)


# ── plain-words search ─────────────────────────────────────────────────────

PQ = {
    "enabled": True,
    "synonyms": {"primary_crops": {"barley growers": "Barley", "malting barley": "Barley"}},
    "numbers": [{"field": "annual_production", "units": ["tonnes", "t"], "label": "tonnes"}],
    "stopwords": ["farm", "farms"],
}
ALLOWED = {"country", "primary_crops", "region", "annual_production", "delivers", "farm_name"}


def test_words_become_conditions_from_options_synonyms_and_numbers():
    reading = plain_query.interpret(agri(plain_query=PQ), "producer",
                                    "barley growers in Canada with 500+ tonnes, organic", ALLOWED)
    conds = {c.field: (c.op, c.values) for c in reading.conditions}
    assert conds == {
        "primary_crops": ("has", ["Barley"]),
        "country": ("in", ["Canada"]),
        "annual_production": ("gte", [500.0]),
    }
    assert "Crops: Barley" in reading.understood()
    assert reading.leftover == "organic"


def test_short_codes_count_only_when_typed_as_stored():
    cfg = agri(plain_query=PQ)
    assert [c.values for c in plain_query.interpret(cfg, "producer", "wheat from ON", ALLOWED).conditions
            if c.field == "region"] == [["ON"]]
    assert not [c for c in plain_query.interpret(cfg, "producer", "wheat on a farm", ALLOWED).conditions
                if c.field == "region"]


@pytest.mark.parametrize(
    ("query", "op", "value"),
    [
        ("at least 1,500 tonnes", "gte", 1500.0),
        ("1,500+ tonnes", "gte", 1500.0),
        ("1,500 tonnes or more", "gte", 1500.0),
        ("under 1,500 tonnes", "lte", 1500.0),
        ("up to 10,000 tonnes", "lte", 10000.0),
        ("1,234,567.5 tonnes", "gte", 1234567.5),
        ("no more than 500 tonnes", "lte", 500.0),
        ("not over 500 tonnes", "lte", 500.0),
        ("no less than 500 tonnes", "gte", 500.0),
        ("no fewer than 1,500 tonnes", "gte", 1500.0),
        # unchanged readings
        ("more than 500 tonnes", "gte", 500.0),
        ("less than 500 tonnes", "lte", 500.0),
        ("500 tonnes", "gte", 500.0),
        ("Canada,500 tonnes", "gte", 500.0),
    ],
)
def test_number_limits_keep_their_size_and_direction(query, op, value):
    reading = plain_query.interpret(agri(plain_query=PQ), "producer", query, ALLOWED)
    assert [(c.op, c.values) for c in reading.conditions if c.field == "annual_production"] == [(op, [value])]
    assert reading.leftover == ""


def test_large_numbers_are_shown_back_in_full():
    reading = plain_query.interpret(agri(plain_query=PQ), "producer", "under 1,500,000 tonnes", ALLOWED)
    assert reading.understood() == ["at most 1500000 tonnes"]


def test_fields_the_searcher_cannot_see_are_never_searched():
    cfg = agri(plain_query=PQ)
    reading = plain_query.interpret(cfg, "producer", "Premium barley", ALLOWED)  # secret_grade is private
    assert {c.field for c in reading.conditions} == {"primary_crops"}
    assert "premium" in reading.leftover
    # and a field left out of the allowed set (e.g. protected for an anonymous viewer)
    reading = plain_query.interpret(cfg, "producer", "500+ tonnes", ALLOWED - {"annual_production"})
    assert reading.conditions == []


def test_disabled_reads_nothing():
    assert plain_query.interpret(agri(), "producer", "Barley in Canada", ALLOWED).conditions == []


def test_a_second_market_reads_its_own_words():
    raw = copy.deepcopy(TALENT)
    raw["discovery"]["plain_query"] = {"enabled": True, "synonyms": {"skills": {"machine learning": "ML"}},
                                       "numbers": [{"field": "experience_years", "units": ["years", "yrs"]}]}
    cfg = MarketplaceConfig(**raw)
    reading = plain_query.interpret(cfg, "candidate", "Python and machine learning, 5+ years",
                                    {"skills", "experience_years"})
    conds = {c.field: (c.op, c.values) for c in reading.conditions}
    assert conds == {"skills": ("has", ["ML", "Python"]), "experience_years": ("gte", [5.0])}


@pytest.mark.parametrize(
    ("plain", "message"),
    [
        ({"enabled": True, "synonyms": {"secret_grade": {"top": "Premium"}}}, "private"),
        ({"enabled": True, "synonyms": {"primary_crops": {"oats": "Oats"}}}, "not an option"),
        ({"enabled": True, "synonyms": {"nope": {"x": "y"}}}, "unknown field"),
        ({"enabled": True, "numbers": [{"field": "country", "units": ["x"]}]}, "not a number field"),
    ],
)
def test_plain_query_config_is_checked(plain, message):
    with pytest.raises(ValueError, match=message):
        agri(plain_query=plain)


def test_matches_needs_every_condition_and_a_value():
    conds = [plain_query.Condition("primary_crops", "has", ["Barley"], ""),
             plain_query.Condition("annual_production", "gte", [500.0], "")]
    assert plain_query.matches({"primary_crops": ["Wheat", "Barley"], "annual_production": 900}, conds)
    assert not plain_query.matches({"primary_crops": ["Barley"], "annual_production": 100}, conds)
    assert not plain_query.matches({"primary_crops": ["Barley"]}, conds)


async def test_search_uses_the_reading_and_says_how_it_read_the_words():
    from app.modules.discovery import service as discovery

    cfg = agri(plain_query=PQ)
    cfg.discovery.ai.vector_search_enabled = False
    docs = [
        {"_id": "p1", "fields": {"farm_name": "A", "primary_crops": ["Barley"], "country": "Canada",
                                 "secret_grade": "Premium"}},
        {"_id": "p2", "fields": {"farm_name": "B", "primary_crops": ["Wheat"], "country": "Canada"}},
    ]
    viewer = {"_id": "b1", "role": "user", "participant_type": "buyer", "has_onboarded": True}
    with patch.object(discovery.repo, "search_profiles", new=AsyncMock(return_value=docs)):
        res = await discovery.search(cfg, query="barley in Canada", participant_type="producer", viewer=viewer)

    assert [r["id"] for r in res["results"]] == ["p1"]
    assert "secret_grade" not in res["results"][0]["fields"]
    assert set(res["understood"]) == {"Crops: Barley", "Country: Canada"}


# ── hiding controls ────────────────────────────────────────────────────────

HIDING = {"hiding": [{"who": "producer", "from_types": ["buyer"], "browse": True}],
          "interest": [{"sender": "producer", "receiver": "buyer"}]}
PRODUCER_USER = {"_id": "u-prod", "participant_type": "producer", "role": "user"}
BUYER_USER = {"_id": "u-buy", "participant_type": "buyer", "role": "user"}


@pytest.fixture
def profiles():
    store = {
        "p-prod": {"_id": "p-prod", "user_id": "u-prod", "participant_type": "producer", "fields": {"region": "ON"}},
        "p-buy": {"_id": "p-buy", "user_id": "u-buy", "participant_type": "buyer", "fields": {"org_name": "Mill"}},
        "p-prod2": {"_id": "p-prod2", "user_id": "u-prod2", "participant_type": "producer", "fields": {}},
    }
    by_user = {p["user_id"]: p for p in store.values()}

    async def update(pid, upd):
        store[pid].update(upd)
        return store[pid]

    with patch("app.modules.profiles.repository.get_profile_by_id", new=AsyncMock(side_effect=store.get)), \
         patch("app.modules.profiles.repository.get_profile_by_user", new=AsyncMock(side_effect=by_user.get)), \
         patch("app.modules.profiles.repository.update_profile", new=update):
        yield store


async def test_a_type_with_a_rule_hides_from_named_profiles_of_the_allowed_types(profiles):
    cfg = agri(privacy=HIDING)
    out = await privacy.update(cfg, PRODUCER_USER, hidden_from_browse=True, hide="p-buy")
    assert out["hidden_from_browse"] is True and out["hidden_from"] == ["p-buy"]
    assert out["hidden_profiles"][0]["profile_id"] == "p-buy"
    assert privacy.hides_from(profiles["p-prod"], "p-buy")

    with pytest.raises(AppError, match="can't hide from that profile"):
        await privacy.update(cfg, PRODUCER_USER, hide="p-prod2")  # producers aren't in from_types
    await privacy.update(cfg, PRODUCER_USER, unhide="p-buy")
    assert not privacy.hides_from(profiles["p-prod"], "p-buy")


async def test_types_without_a_rule_cannot_hide(profiles):
    with pytest.raises(ForbiddenError):
        await privacy.update(agri(privacy=HIDING), BUYER_USER, hidden_from_browse=True)
    no_browse = {"hiding": [{"who": "producer", "from_types": ["buyer"], "browse": False}]}
    with pytest.raises(ForbiddenError, match="browse"):
        await privacy.update(agri(privacy=no_browse), PRODUCER_USER, hidden_from_browse=True)


async def test_a_profile_hidden_from_the_viewer_reads_as_missing(profiles):
    profiles["p-prod"]["privacy"] = {"hidden_from": ["p-buy"]}
    with pytest.raises(NotFoundError):
        await privacy.guard_view(profiles["p-prod"], BUYER_USER)
    await privacy.guard_view(profiles["p-prod"], {"_id": "admin", "role": "admin"})


async def test_search_drops_hidden_profiles_only_when_hiding_is_configured():
    from app.modules.discovery import service as discovery

    res = {"results": [{"id": "a"}, {"id": "b"}], "total": 2}
    with patch("app.modules.profiles.privacy.hidden_profile_ids", new=AsyncMock(return_value={"a"})) as hidden:
        out = await discovery._drop_hidden(agri(privacy=HIDING), dict(res), BUYER_USER)
        assert [r["id"] for r in out["results"]] == ["b"] and out["total"] == 1
        await discovery._drop_hidden(agri(), dict(res), BUYER_USER)
        assert hidden.await_count == 1  # no rule, no lookup


async def test_interest_is_sent_once_and_only_along_a_configured_rule(profiles):
    cfg = agri(privacy=HIDING)
    with patch("app.modules.notifications.service.create_notification", new=AsyncMock()) as notify:
        assert (await privacy.signal_interest(cfg, PRODUCER_USER, "p-buy"))["sent"] is True
        assert (await privacy.signal_interest(cfg, PRODUCER_USER, "p-buy"))["already"] is True
        with pytest.raises(NotFoundError):
            await privacy.signal_interest(cfg, BUYER_USER, "p-prod")  # no buyer -> producer rule
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["user_id"] == "u-buy"
    assert notify.await_args.kwargs["data"]["candidate_id"] == "p-prod"


def test_hiding_config_names_real_types():
    with pytest.raises(ValueError, match="unknown participant type"):
        agri(privacy={"hiding": [{"who": "farmer", "from_types": ["buyer"]}]})


# ── profile media ──────────────────────────────────────────────────────────

MEDIA = {
    "producer": [
        {"name": "farm_photo", "kind": "image", "role": "avatar", "shown": "after_reveal"},
        {"name": "field_photo", "kind": "image", "role": "gallery", "max": 3, "shown": "after_opt_in"},
    ],
    "buyer": [{"name": "buyer_logo", "kind": "image", "role": "avatar", "shown": "any"},
              {"name": "buyer_terms", "kind": "document", "role": "document", "max": 2, "shown": "after_opt_in"}],
}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
SVG = b"<svg xmlns='http://www.w3.org/2000/svg'>"


def test_media_upload_rules():
    cfg = agri(media=MEDIA)
    assert media.check_upload(cfg, "field_photo", PRODUCER_USER, PNG, 0) == ("private", "image/png")
    assert media.check_upload(cfg, "buyer_logo", BUYER_USER, PNG, 0) == ("public", "image/png")
    with pytest.raises(ForbiddenError):
        media.check_upload(cfg, "field_photo", BUYER_USER, PNG, 0)
    with pytest.raises(AppError, match="isn't a JPEG"):
        media.check_upload(cfg, "field_photo", PRODUCER_USER, SVG, 0)
    with pytest.raises(AppError, match="up to 3"):
        media.check_upload(cfg, "field_photo", PRODUCER_USER, PNG, 3)
    assert media.check_upload(cfg, "buyer_terms", BUYER_USER, b"%PDF-1.7", 0)[1] == "application/pdf"


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"farmer": []}, "unknown participant type"),
        ({"producer": [{"name": "a_pic", "role": "avatar"}, {"name": "b_pic", "role": "avatar"}]}, "only one"),
        ({"producer": [{"name": "a_pic", "role": "avatar", "max": 2}]}, "one picture"),
        ({"producer": [{"name": "a_doc", "role": "gallery", "kind": "document"}]}, "must be an image"),
        ({"producer": [{"name": "same"}], "buyer": [{"name": "same"}]}, "already used"),
        ({"producer": [{"name": "onboarding"}]}, "already used"),
    ],
)
def test_media_config_is_checked(bad, message):
    with pytest.raises(ValueError, match=message):
        agri(media=bad)


async def test_media_for_owner_shows_only_what_the_rule_allows():
    cfg = agri(media=MEDIA)
    files = [
        {"_id": "f1", "user_id": "u-prod", "category": "farm_photo", "created_at": "1"},
        {"_id": "f2", "user_id": "u-prod", "category": "field_photo", "created_at": "2"},
        {"_id": "f3", "user_id": "u-prod", "category": "general", "created_at": "3"},
    ]
    with patch("app.modules.files.repository.list_files_for_user", new=AsyncMock(return_value=files)), \
         patch.object(media, "connected", new=AsyncMock(return_value=True)), \
         patch.object(media, "revealed", new=AsyncMock(return_value=False)):
        stranger = await media.media_for_owner(cfg, "u-prod", "producer", BUYER_USER)
        owner = await media.media_for_owner(cfg, "u-prod", "producer", PRODUCER_USER)
        avatar = await media.avatar_id(cfg, "u-prod", "producer", "u-buy")

    assert stranger["avatar"] is None and [g["id"] for g in stranger["gallery"]] == ["f2"]
    assert stranger["locked"] == [{"kind": "farm_photo", "shown": "after_reveal"}]
    assert owner["avatar"]["id"] == "f1" and owner["locked"] == []
    assert avatar is None  # the picture waits for the reveal
    assert all(i["id"] != "f3" for i in owner["gallery"] + owner["documents"])  # ordinary uploads aren't media


async def test_can_open_follows_the_kind_rule():
    cfg = agri(media=MEDIA)
    doc = {"user_id": "u-prod", "category": "field_photo"}
    with patch.object(media, "connected", new=AsyncMock(return_value=False)):
        assert not await media.can_open(cfg, doc, BUYER_USER)
        assert await media.can_open(cfg, doc, PRODUCER_USER)
    with patch.object(media, "connected", new=AsyncMock(return_value=True)):
        assert await media.can_open(cfg, doc, BUYER_USER)


async def test_revealed_means_past_the_first_disclosure_level():
    cfg = agri()
    deal = {"parties": [{"user_id": "u-prod"}, {"user_id": "u-buy"}], "disclosure_level": "anonymous"}
    with patch("app.modules.deals.repository.list_deals_for_user", new=AsyncMock(return_value=[deal])):
        assert not await media.revealed(cfg, "u-prod", "u-buy")
        deal["disclosure_level"] = "named"
        assert await media.revealed(cfg, "u-prod", "u-buy")


# ── reachability comparator ───────────────────────────────────────────────

REACH = {
    "per_target": {
        "producer": {
            "vector_weight": 0.5,
            "slots": [{
                "name": "reach", "comparator": "reachability", "fields": ["region"], "weight": 0.5,
                "reach": {
                    "ways": [
                        {"score": 0.8, "label": "the producer delivers",
                         "when": {"field": "delivers", "op": "equals", "value": "yes"}},
                        {"score": 1.0, "label": "the buyer collects",
                         "when": {"side": "searcher", "field": "collects", "op": "equals", "value": "yes"}},
                    ],
                    "factors": [
                        {"factor": 0.5, "label": "cold chain needed",
                         "when": {"side": "searcher", "field": "needs_cold_chain", "op": "equals", "value": "yes"}},
                    ],
                },
            }],
        }
    }
}


def _slot(cfg: MarketplaceConfig):
    return cfg.discovery.matching.profile_for("producer").slots[0]


@pytest.mark.parametrize(
    ("buyer", "producer", "score", "words"),
    [
        ({"region": "ON"}, {"region": "ON"}, 1.0, "same region"),
        ({"region": "ON"}, {"region": "BC", "delivers": "yes"}, 0.8, "the producer delivers"),
        ({"region": "ON", "collects": "yes"}, {"region": "BC", "delivers": "yes"}, 1.0, "the buyer collects"),
        ({"region": "ON"}, {"region": "BC"}, 0.0, "no way across"),
        ({"region": "ON", "needs_cold_chain": "yes"}, {"region": "ON"}, 0.5, "cold chain needed"),
        ({}, {"region": "ON"}, 0.0, "missing"),
    ],
)
def test_reachability_asks_whether_anything_prevents_the_pair(buyer, producer, score, words):
    got, how = reach_score(_slot(agri(matching=REACH)), buyer, producer)
    assert got == pytest.approx(score)
    assert words in how


def test_reach_config_is_checked():
    bad = copy.deepcopy(REACH)
    bad["per_target"]["producer"]["slots"][0]["reach"]["ways"][0]["when"]["field"] = "nope"
    with pytest.raises(ValueError, match="unknown field 'nope'"):
        agri(matching=bad)
    wrong = copy.deepcopy(REACH)
    wrong["per_target"]["producer"]["slots"][0]["comparator"] = "scalar_eq"
    with pytest.raises(ValueError, match="only applies to comparator reachability"):
        agri(matching=wrong)


# ── guided walk ───────────────────────────────────────────────────────────

WALK = {"guided_walk": {"searcher_type": "buyer", "target_type": "producer",
                        "slip": {"field": "season", "days": 30, "slot": "reach"}},
        "questions": {"producer": ["How is barley graded?"]}}


def _walk_cfg() -> MarketplaceConfig:
    matching = copy.deepcopy(REACH)
    matching["per_target"]["producer"]["hard_gates"] = [
        {"name": "certified", "field": "country", "op": "equals", "value": "Canada"},
    ]
    return agri(matching=matching, showcase=WALK)


def test_walk_config_is_checked():
    bad = copy.deepcopy(WALK)
    bad["guided_walk"]["slip"]["field"] = "region"
    with pytest.raises(ValueError, match="not a date_range"):
        agri(showcase=bad)
    with pytest.raises(ValueError, match="unknown participant type"):
        agri(showcase={"questions": {"farmer": ["?"]}})


async def test_anchor_pair_is_the_best_pair_a_route_lets_through():
    cfg = _walk_cfg()
    buyers = [{"_id": "b2", "user_id": "u2", "is_synthetic": True, "fields": {}},
              {"_id": "b1", "user_id": "u1", "is_synthetic": True, "fields": {}},
              {"_id": "b9", "user_id": "u9", "is_synthetic": False, "fields": {}}]
    unlocked = {"gates": [{"name": "certified", "unlocked": True, "unlocked_by": {"rationale": "equivalent cert"}}]}
    plain = {"gates": [{"name": "certified", "passed": True}]}
    results = {
        "b1": [{"id": "p1", "score": 0.7, "score_breakdown": unlocked}, {"id": "p9", "score": 0.99, "score_breakdown": plain}],
        "b2": [{"id": "p2", "score": 0.9, "score_breakdown": unlocked}],
    }

    async def matches(config, *, profile_id, **_):
        return {"results": results.get(profile_id, [])}

    with patch("app.modules.profiles.repository.list_profiles", new=AsyncMock(return_value=buyers)), \
         patch("app.modules.profiles.repository.get_profile_by_id",
               new=AsyncMock(side_effect=lambda pid: {"_id": pid, "participant_type": "producer", "fields": {}})), \
         patch("app.modules.discovery.matching.suggested_matches", new=matches):
        pair = await walk.anchor_pair(cfg, fresh=True)

    assert pair["searcher"]["profile_id"] == "b2" and pair["target"]["profile_id"] == "p2"
    assert pair["route"] == "equivalent cert" and pair["gate"] == "certified"


async def test_slip_is_refused_outside_a_demo(mode):
    mode("off")
    with pytest.raises(ForbiddenError):
        await walk.scripted_slip(_walk_cfg())


async def test_slip_moves_the_window_and_undo_restores_it(mode):
    mode("showcase")
    cfg = _walk_cfg()
    target = {"_id": "p2", "user_id": "u-p2", "participant_type": "producer",
              "fields": {"season": ["2027-03-01", "2027-04-30"]}}
    searcher = {"_id": "b2", "user_id": "u2", "participant_type": "buyer", "fields": {}}
    store = {"p2": target, "b2": searcher}
    slipped: dict = {"doc": None}

    async def update(pid, upd):
        store[pid].update(upd)
        slipped["doc"] = store[pid] if upd.get(walk.SLIP_KEY) else None
        return store[pid]

    entry = {"id": "p2", "score": 0.8, "score_breakdown": {"slots": {"reach": {"score": 1.0}}}}
    pair = {"searcher": {"profile_id": "b2"}, "target": {"profile_id": "p2"}}
    with patch.object(walk, "anchor_pair", new=AsyncMock(return_value=pair)), \
         patch.object(walk, "_slipped_profile", new=AsyncMock(side_effect=lambda: slipped["doc"])), \
         patch.object(walk, "_entry", new=AsyncMock(return_value=entry)), \
         patch("app.modules.profiles.repository.get_profile_by_id", new=AsyncMock(side_effect=store.get)), \
         patch("app.modules.profiles.repository.update_profile", new=update):
        out = await walk.scripted_slip(cfg)
        assert out["slipped"] is True and out["days"] == 30
        assert target["fields"]["season"] == ["2027-03-31", "2027-05-30"]
        assert out["after"]["slot"] == "reach" and out["after"]["slot_score"] == 1.0
        again = await walk.scripted_slip(cfg)
        assert again["slipped"] is True and target["fields"]["season"] == ["2027-03-31", "2027-05-30"]
        await walk.scripted_slip(cfg, undo=True)

    assert target["fields"]["season"] == ["2027-03-01", "2027-04-30"]
    assert target[walk.SLIP_KEY] is None


async def test_curated_questions_replace_the_generic_ones():
    from app.modules.showcase import service as showcase

    asked = []

    async def ask(*, query, vertical):
        asked.append(query)
        return SimpleNamespace(answer="a", answered=True, citations=[])

    with patch.object(showcase.knowledge_service, "ask", new=ask), \
         patch.object(showcase.repo, "upsert", new=AsyncMock()):
        await showcase._precompute_qa_for_type(_walk_cfg(), "producer", "producer")
        await showcase._precompute_qa_for_type(_walk_cfg(), "buyer", "buyer")
    assert asked[0] == "How is barley graded?"
    assert len(asked) == 1 + len(showcase._QA_TEMPLATES)
