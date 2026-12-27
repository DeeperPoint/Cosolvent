"""D2: one picture beside a participant, the same on every path (files/picture.py).

The upload of the type's avatar kind wins when the viewer may open it (its ``shown`` rule);
else the public ``profile_image`` field; else ``source: "none"`` and the front end draws its
placeholder. A synthetic participant's picture says it is generated. Every profile schema has
``profile_image``, declared or not, so an import never drops it.

Market: tests/test_config/agriculture.yaml, with a producer avatar kind added where a test
needs one. A buyer ("ub-1") looks at a producer ("u-p1").
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from pydantic import ValidationError

from app.core.marketplace_config import IMAGE_FIELD, MarketplaceConfig, load_marketplace_config
from app.engine.visibility_engine import Viewer
from app.modules.communication import service as comm_service
from app.modules.deals import service as deals_service
from app.modules.discovery import matching
from app.modules.discovery import service as discovery
from app.modules.files.picture import MARK_LABEL, SYNTHETIC_UPLOAD_LABEL, pictures_for
from app.modules.profiles import service as profiles_service

ROOT = Path(__file__).parent.parent.parent
FIXTURES = Path(__file__).parent.parent / "test_config"
MARK = "media/profiles/grain/cs-demo-producer-001.png"


def _raw() -> dict[str, Any]:
    return yaml.safe_load((FIXTURES / "agriculture.yaml").read_text())


def config(shown: str | None = None) -> MarketplaceConfig:
    raw = _raw()
    if shown:
        raw["media"] = {"producer": [{"name": "logo", "kind": "image", "role": "avatar", "shown": shown}]}
    return MarketplaceConfig(**raw)


CONFIG = config()
FIRST = CONFIG.story_progression.disclosure_levels[0]
LATER = CONFIG.story_progression.disclosure_levels[1]
BUYER = Viewer(user_id="ub-1")
BUYER_USER = {"_id": "ub-1", "participant_type": "buyer", "role": "user", "has_onboarded": True}
BUYER_PROFILE = {"_id": "b-1", "user_id": "ub-1", "participant_type": "buyer", "status": "active",
                 "fields": {"org_name": "Mill Co"}}


def producer(mark: str | None = MARK, synthetic: bool = True) -> dict[str, Any]:
    fields: dict[str, Any] = {"farm_name": "North Ridge", "country": "Canada", "primary_crops": ["Wheat"]}
    if mark:
        fields[IMAGE_FIELD] = mark
    return {"_id": "p-1", "user_id": "u-p1", "participant_type": "producer", "status": "active",
            "is_synthetic": synthetic, "fields": fields}


def deal(level: str) -> dict[str, Any]:
    return {"_id": "d1", "status": "active", "disclosure_level": level, "parties": [
        {"user_id": "ub-1", "participant_type": "buyer", "role": "principal", "status": "active"},
        {"user_id": "u-p1", "participant_type": "producer", "role": "principal", "status": "active"}]}


def uploads(*ids: str) -> Any:
    docs = [{"_id": i, "user_id": "u-p1", "category": "logo", "created_at": f"2026-12-0{n + 1}"}
            for n, i in enumerate(ids)]
    return patch("app.modules.files.repository.list_files_in_categories", new=AsyncMock(return_value=docs))


def conversations(*statuses: str) -> Any:
    convs = [{"status": s, "participants": [{"user_id": "ub-1"}, {"user_id": "u-p1"}]} for s in statuses]
    return patch("app.modules.communication.repository.list_conversations_for_user",
                 new=AsyncMock(return_value=convs))


def deals(*levels: str) -> Any:
    return patch("app.modules.deals.repository.list_deals_for_user",
                 new=AsyncMock(return_value=[deal(lvl) for lvl in levels]))


async def picture(cfg: MarketplaceConfig, viewer: Viewer, prof: dict[str, Any] | None = None) -> dict[str, Any]:
    prof = prof or producer()
    return dict((await pictures_for(cfg, viewer, [prof]))[prof["user_id"]])


# ── every schema has the field ─────────────────────────────────────────────

MARKETS = sorted(ROOT.glob("marketplace*.yaml")) + sorted(FIXTURES.glob("*.yaml"))


@pytest.mark.parametrize("path", MARKETS, ids=lambda p: p.name)
def test_every_profile_schema_has_the_picture_field(path):
    cfg = load_marketplace_config(path)
    for slug, schema in cfg.profile_schemas.items():
        fields = [f for f in schema.all_fields if f.name == IMAGE_FIELD]
        assert len(fields) == 1, slug
        assert fields[0].type == "file" and not fields[0].required


def test_a_declared_picture_field_is_kept_as_declared():
    raw = _raw()
    raw["profile_schemas"]["producer"]["sections"][-1]["fields"].append(
        {"name": IMAGE_FIELD, "label": "Farm logo", "type": "file", "visibility": "protected"})
    declared = MarketplaceConfig(**raw).profile_schemas["producer"].get_field(IMAGE_FIELD)
    assert declared is not None and declared.label == "Farm logo" and declared.visibility == "protected"


@pytest.mark.parametrize("bad", [{"type": "text"}, {"type": "file", "required": True}])
def test_a_picture_field_must_be_an_optional_file(bad):
    raw = _raw()
    raw["profile_schemas"]["producer"]["sections"][0]["fields"].append(
        {"name": IMAGE_FIELD, "label": "Picture", **bad})
    with pytest.raises(ValidationError, match="optional 'file' field"):
        MarketplaceConfig(**raw)


def test_the_picture_is_never_asked_for_and_does_not_lower_strength():
    names = [f.name for f in profiles_service._answerable_fields(CONFIG, "producer")]
    assert IMAGE_FIELD not in names
    full = {f.name: "x" for f in profiles_service._answerable_fields(CONFIG, "producer")}
    assert profiles_service._profile_strength(CONFIG, "producer", full) == 100


# ── which picture ──────────────────────────────────────────────────────────

async def test_a_synthetic_mark_is_labelled_generated():
    pic = await picture(CONFIG, BUYER)
    assert pic == {"source": "field", "file_id": None, "url": MARK, "generated": True, "label": MARK_LABEL}


async def test_a_real_participant_with_no_picture_gets_the_placeholder():
    pic = await picture(CONFIG, BUYER, producer(mark=None, synthetic=False))
    assert pic["source"] == "none" and pic["generated"] is False and pic["label"] is None


async def test_a_real_participants_own_image_field_is_not_labelled():
    pic = await picture(CONFIG, BUYER, producer(mark="/media/logo.png", synthetic=False))
    assert pic["source"] == "field" and pic["generated"] is False and pic["label"] is None


async def test_a_field_the_viewer_cannot_read_gives_no_picture():
    # ``fields`` reach pictures_for already filtered for the viewer: no field, no picture.
    pic = await picture(CONFIG, BUYER, producer(mark=None))
    assert pic["source"] == "none"


async def test_an_upload_shown_to_anyone_wins_over_the_mark():
    with uploads("f-old", "f-new"):
        pic = await picture(config("any"), BUYER)
    assert pic["source"] == "upload" and pic["file_id"] == "f-new"
    assert pic["generated"] is True and pic["label"] == SYNTHETIC_UPLOAD_LABEL


async def test_signed_out_never_opens_an_upload():
    with uploads("f1"):
        pic = await picture(config("any"), Viewer())
    assert pic["source"] == "field"


@pytest.mark.parametrize("shown, deal_levels, convs, sees", [
    pytest.param("after_opt_in", [], [], False, id="opt-in:strangers"),
    pytest.param("after_opt_in", [], ["active"], True, id="opt-in:accepted-conversation"),
    pytest.param("after_opt_in", [], ["closed", "active"], False, id="opt-in:latest-conversation-closed"),
    pytest.param("after_opt_in", [FIRST], [], True, id="opt-in:shared-deal"),
    pytest.param("after_reveal", [FIRST], ["active"], False, id="reveal:deal-at-first-stage"),
    pytest.param("after_reveal", [LATER], [], True, id="reveal:deal-past-first-stage"),
])
async def test_an_upload_follows_its_shown_rule(shown, deal_levels, convs, sees):
    with uploads("f1"), deals(*deal_levels), conversations(*convs):
        pic = await picture(config(shown), BUYER)
    assert pic["source"] == ("upload" if sees else "field")


@pytest.mark.parametrize("viewer", [Viewer(user_id="u-p1"), Viewer(user_id="adm", is_admin=True)],
                         ids=["owner", "admin"])
async def test_owner_and_admin_always_see_the_upload(viewer):
    with uploads("f1"):
        pic = await picture(config("after_reveal"), viewer)
    assert pic["source"] == "upload"


async def test_a_list_reads_files_and_standing_once():
    profs = [{**producer(), "user_id": f"u-{i}", "_id": f"p-{i}"} for i in range(5)]
    files = AsyncMock(return_value=[])
    convs = AsyncMock(return_value=[])
    with patch("app.modules.files.repository.list_files_in_categories", new=files), \
            patch("app.modules.communication.repository.list_conversations_for_user", new=convs):
        await pictures_for(config("after_opt_in"), BUYER, profs)
    assert files.await_count == 1


# ── every path carries it ──────────────────────────────────────────────────

def _repo_patches():
    return (patch.object(discovery.repo, "search_profiles", new=AsyncMock(return_value=[producer()])),
            patch.object(discovery.repo, "count_profiles", new=AsyncMock(return_value=1)))


async def test_search_results_carry_the_picture():
    a, b = _repo_patches()
    with a, b:
        res = await discovery.search(CONFIG, viewer=BUYER_USER)
    assert res["results"][0]["picture"]["url"] == MARK


async def test_browse_results_carry_the_picture():
    a, b = _repo_patches()
    with a, b:
        res = await discovery.list_type(CONFIG, "producer", viewer=None)
    assert res["results"][0]["picture"]["url"] == MARK


async def test_matches_carry_the_picture():
    cand = {"id": "p-1", "score": 0.8, "metadata": {"participant_type": "producer"}, "profile": producer()}
    with patch.object(matching.profiles_repo, "get_profile_by_id", new=AsyncMock(return_value=BUYER_PROFILE)), \
            patch.object(matching.vector_service, "get_profile_embedding", new=AsyncMock(return_value=[0.1] * 4)), \
            patch.object(matching.vector_service, "find_similar_profiles", new=AsyncMock(return_value=[cand])), \
            patch.object(matching, "active_escape_hatches", new=AsyncMock(return_value={})), \
            patch.object(matching, "maybe_record_gate_gap", new=AsyncMock()):
        out = await matching.suggested_matches(CONFIG, profile_id="b-1", type_slug="buyer", viewer=BUYER_USER)
    entry = (out["results"] + out.get("gated", []))[0]
    assert entry["picture"]["url"] == MARK and entry["picture"]["label"] == MARK_LABEL


async def test_conversations_carry_the_picture():
    profiles = {"u-p1": producer(), "ub-1": BUYER_PROFILE}
    conv = {"id": "c1", "participants": [{"user_id": "ub-1", "participant_type": "buyer"},
                                         {"user_id": "u-p1", "participant_type": "producer"}]}
    with patch("app.modules.profiles.repository.get_profile_by_user",
               new=AsyncMock(side_effect=lambda uid: profiles.get(uid))):
        out = await comm_service._with_people(conv, CONFIG, "ub-1")
    pics = {p["user_id"]: p["picture"] for p in out["participants"]}
    assert pics["u-p1"]["url"] == MARK and pics["ub-1"]["source"] == "none"


async def test_the_profile_view_carries_the_picture():
    with patch.object(profiles_service.repo, "get_profile_by_id", new=AsyncMock(return_value=producer())):
        res = await profiles_service.get_profile("p-1", "producer", CONFIG, current_user=BUYER_USER)
    assert res["picture"]["url"] == MARK


@pytest.mark.parametrize("level, source", [(FIRST, "none"), (LATER, "field")], ids=["anonymous", "past-first"])
async def test_deal_parties_show_a_picture_only_past_the_anonymous_stage(level, source):
    profiles = {"u-p1": producer(), "ub-1": BUYER_PROFILE}
    with patch("app.modules.profiles.repository.get_profile_by_user",
               new=AsyncMock(side_effect=lambda uid: profiles.get(uid))):
        out = await deals_service._labelled(deal(level), CONFIG)
    pic = next(p for p in out["parties"] if p["user_id"] == "u-p1")["picture"]
    assert pic["source"] == source


async def test_deal_parties_past_the_first_stage_see_an_after_reveal_upload():
    profiles = {"u-p1": producer(), "ub-1": BUYER_PROFILE}
    with uploads("f1"), patch("app.modules.profiles.repository.get_profile_by_user",
                              new=AsyncMock(side_effect=lambda uid: profiles.get(uid))):
        out = await deals_service._labelled(deal(LATER), config("after_reveal"))
    pic = next(p for p in out["parties"] if p["user_id"] == "u-p1")["picture"]
    assert pic["source"] == "upload" and pic["file_id"] == "f1"
