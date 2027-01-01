"""One deal, walked through the public API from match story to agreed Deal Brief.

Deal assembly does not execute a deal. It keeps a record of each version of the match
story as the participants add information and decide, and ends in a Deal Brief that
both sides have agreed to. This test is the skeletal process that shows it working.

Needs a running stack with the example market (producer and buyer), public signup on
and no demo mode. It uses no AI provider: the deterministic story composer is enough.
"""

from __future__ import annotations

import pytest

from tests.e2e.helpers import (
    get_base_url,
    new_client,
    random_email,
    require_mode,
    signup_user,
)

PASSWORD = "UserPass123!"


def _ok(response):
    assert response.status_code < 300, f"{response.request.url.path}: {response.status_code} {response.text}"
    return response.json()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_deal_assembly_from_match_story_to_agreed_brief():
    require_mode("RUN_INTEGRATION")
    base_url = get_base_url("INTEGRATION_BASE_URL")
    producer = new_client(base_url)
    buyer = new_client(base_url)

    try:
        await signup_user(producer, random_email("producer"), PASSWORD, "producer")
        buyer_auth = await signup_user(buyer, random_email("buyer"), PASSWORD, "buyer")

        opened = _ok(await producer.post("/api/deals", json={
            "counterparty_user_id": buyer_auth["user_id"],
            "context": "Durum wheat for the coming crop year.",
        }))
        base = f"/api/deals/{opened['id']}"
        first = opened["current_version"]
        assert (opened["disclosure_level"], first["seq"], first["state"]) == ("anonymous", 1, "published")

        async def current(client=producer):
            return _ok(await client.get(base))

        async def respond(client, kind, text=None, **params):
            view = await current(client)
            return _ok(await client.post(f"{base}/respond", json={
                "type": kind,
                "content_hash": view["current_version"]["content_hash"],
                "text": text,
                "params": [{"key": k, "label": k.replace("_", " "), "value": v} for k, v in params.items()],
            }))

        async def both_agree():
            await respond(producer, "acknowledge")
            view = await respond(buyer, "acknowledge")
            assert view["current_version"]["state"] in ("milestone",), view["current_version"]
            return view

        async def both_move_on(level):
            consent = {"scope": "disclosure_advance"}
            _ok(await producer.post(f"{base}/consent", json=consent))
            view = _ok(await buyer.post(f"{base}/consent", json=consent))
            assert view["disclosure_level"] == level

        # New information makes a new version; the old one is kept and can't be agreed to.
        view = await respond(buyer, "annotate", "We need No. 1 durum.",
                             product="No. 1 durum wheat", quantity="800 MT")
        assert view["current_version"]["seq"] == 2
        stale = await producer.post(f"{base}/respond", json={
            "type": "acknowledge", "content_hash": first["content_hash"]})
        assert stale.status_code == 409

        view = await respond(producer, "correct", "We can supply 600 MT, not 800.", quantity="600 MT")
        assert view["current_version"]["seq"] == 3

        # A protected value is held back until its owner releases it.
        view = await respond(producer, "annotate", "Our price is attached.", price="420 CAD/MT")
        assert [w["key"] for w in view["current_version"]["withheld"]] == ["price"]

        # Each disclosure stage needs a version both accept, then consent from both.
        await both_agree()
        await both_move_on("named")
        await both_agree()
        await both_move_on("deal_context")
        await both_agree()

        view = _ok(await buyer.post(f"{base}/instrument", json={"instrument": "spot_purchase"}))
        assert not view["current_version"]["is_final_candidate"]
        await respond(buyer, "annotate", "Delivery in October.", delivery_window="October 2027")
        view = _ok(await producer.post(f"{base}/consent", json={"scope": "attribute", "target": "price"}))
        assert view["current_version"]["is_final_candidate"], view["current_version"]["template_result"]
        assert (await buyer.get(f"{base}/brief")).status_code == 404

        view = await both_agree()
        assert view["status"] == "brief_ready"

        brief = _ok(await buyer.get(f"{base}/brief"))["markdown"]
        for agreed in ("No. 1 durum wheat", "600 MT", "420 CAD/MT", "October 2027"):
            assert agreed in brief
        assert "800 MT" not in brief

        # The record keeps every version, including the ones that were replaced.
        view = await current()
        assert [v["seq"] for v in view["versions"]] == list(range(1, len(view["versions"]) + 1))
        assert "superseded" in {v["state"] for v in view["versions"]}
        versions_at_brief = len(view["versions"])

        # A settled matter can be reopened: a new version, not a rewrite.
        assert _ok(await producer.post(f"{base}/handoff"))["status"] == "handoff"
        view = _ok(await buyer.post(f"{base}/reopen", json={"matter": "Delivery moved to November."}))
        assert view["status"] == "active"
        assert len(view["versions"]) == versions_at_brief + 1
    finally:
        await producer.aclose()
        await buyer.aclose()
