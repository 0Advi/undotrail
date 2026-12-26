from __future__ import annotations

import asyncio
import re
from importlib.resources import files

import httpx2
import pytest
from conftest import RULE

from undotrail.ui import ASSETS, app

ASK = RULE | {"approve": {"amount": {"gt": 100}}}


@pytest.fixture
async def web(make, journal, bank):
    e = make(rule=ASK, tools={"bank.cancel_refund": {"approve": True}})
    page = httpx2.ASGITransport(app=app(e.config, journal, "tok", {"bank": bank.server}))
    async with httpx2.AsyncClient(transport=page, base_url="http://test", headers={"X-Token": "tok"}) as client:
        yield client, e


def add(e, state, args=None, **more):
    action, _ = e.journal.claim(
        run="r", server="bank", tool="refund", args=args or {"charge": "<b>x</b>", "amount": 500}, state=state,
        fingerprint=str(more or state), owner=None, window=0,
    )  # fmt: skip
    return action


async def test_nothing_without_the_key(web):
    client, e = web
    a = add(e, "waiting")
    paths = ["/api/actions", f"/api/actions/{a.id}", "/api/sessions/r/undo", "/api/undo", "/api/tools"]
    for headers in ({"X-Token": ""}, {"X-Token": "bad"}, {"X-Token": "é"}):
        headers = {k: v.encode() for k, v in headers.items()}
        assert {(await client.get(p, headers=headers)).status_code for p in paths} == {403}
        assert (await client.post(f"/api/actions/{a.id}/approve", headers=headers, json={})).status_code == 403
    assert e.journal.get(a.id).state == "waiting"


async def test_the_page_keeps_its_own_rules(web):
    client, _ = web
    page = await client.get("/")
    policy = page.headers["content-security-policy"]
    assert "unsafe" not in policy
    # What the policy would block must not be in the page, or it breaks without anybody noticing.
    assert not re.search(r"<style|\sstyle=|<script(?![^>]*\ssrc=)|\son\w+=", page.text)
    assert "https://" not in re.sub(r"<!--.*?-->", "", page.text)
    for name, kind in ASSETS.items():
        got = await client.get(f"/{name}")
        assert (got.status_code, got.headers["content-type"].split(";")[0]) == (200, kind)
    assert (await client.get("/licenses")).status_code == 404
    script = files("undotrail").joinpath("web/app.js").read_text("utf-8")
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|\.style\b", script)


async def test_every_mark_and_icon_exists():
    web = files("undotrail").joinpath("web")
    ids = set(re.findall(r'<symbol id="([\w-]+)"', web.joinpath("index.html").read_text("utf-8")))
    script = web.joinpath("app.js").read_text("utf-8")
    used = {f"i-{n}" for n in re.findall(r'icon\("([\w-]+)"\)', script)} | set(re.findall(r'"(m-\w+)"', script))
    assert used <= ids


async def test_decisions(web):
    client, e = web
    a, b, c = add(e, "waiting"), add(e, "unknown"), add(e, "sending")
    e.journal.move(c, "done", owner=None, value={"id": 1})
    data = (await client.get("/api/actions")).json()
    rows = {r["id"]: r for r in data["actions"]}
    assert rows[c.id]["undo"]["possible"] and not rows[a.id]["undo"]["possible"]
    one = (await client.get(f"/api/actions/{a.id}")).json()
    assert one["why_asked"] == [{"arg": "amount", "text": "amount is over 100"}]

    assert (await client.post(f"/api/actions/{a.id}/deny", json={"reason": "too much"})).status_code == 200
    assert e.journal.get(a.id).note == "a person said: deny: too much"
    assert (await client.post(f"/api/actions/{a.id}/approve", json={})).status_code == 409
    assert (await client.post(f"/api/actions/{b.id}/happened", json={})).status_code == 200
    assert (await client.post(f"/api/actions/{b.id}/explode", json={})).status_code == 404
    assert (await client.post("/api/actions/none/deny", json={})).status_code == 404

    new = (await client.get(f"/api/actions?after={data['seq']}")).json()
    assert {r["id"]: r["state"] for r in new["actions"]} == {a.id: "denied", b.id: "done"}
    assert (await client.get(f"/api/actions?after={new['seq']}")).json()["actions"] == []


async def test_an_approval_can_be_taken_back_until_it_runs(web):
    client, e = web
    a = add(e, "waiting")
    await client.post(f"/api/actions/{a.id}/approve", json={})
    assert (await client.post(f"/api/actions/{a.id}/withdraw", json={})).json()["state"] == "waiting"


async def test_a_request_that_is_too_old_cannot_be_approved(web):
    client, e = web
    a = add(e, "waiting")
    e.journal.db.execute("UPDATE actions SET created = created - 90000")
    assert (await client.get("/api/actions")).json()["actions"][0]["expired"]
    got = await client.post(f"/api/actions/{a.id}/approve", json={})
    assert (got.status_code, e.journal.get(a.id).state) == (409, "waiting")


async def test_undo_one(web, bank):
    client, e = web
    a = add(e, "sending")
    e.journal.move(a, "done", owner=None, value=bank._pay("c1", 5, ""))
    assert (await client.get(f"/api/actions/{a.id}")).json()["undo_call"] == {
        "tool": "bank.cancel_refund",
        "args": {"id": 1},
    }
    assert (await client.post(f"/api/actions/{a.id}/undo", json={})).json()["state"] == "undone"
    assert bank.refunds == {}
    assert (await client.post(f"/api/actions/{a.id}/undo", json={})).status_code == 409


async def test_undo_a_session_runs_what_was_shown_or_nothing(web, bank):
    client, e = web
    for n in (1, 2):
        a = add(e, "sending", {"charge": "c1", "amount": n}, n=n)
        e.journal.move(a, "done", owner=None, value=bank._pay("c1", n, ""))
    seen = (await client.get("/api/sessions/r/undo")).json()
    assert [(s["plan"], s["undo_args"], s["asks"]) for s in seen["steps"]] == [
        ("undo", {"id": 2}, True),
        ("undo", {"id": 1}, True),
    ]
    late = add(e, "sending", {"charge": "c1", "amount": 3}, n=3)
    assert (await client.post("/api/sessions/r/undo", json={"plan": seen["plan"]})).status_code == 412
    assert (await client.post("/api/sessions/r/undo", json={})).status_code == 412
    assert len(bank.refunds) == 2

    e.journal.move(late, "failed", owner=None)
    seen = (await client.get("/api/sessions/r/undo")).json()
    assert (await client.post("/api/sessions/r/undo", json={"plan": seen["plan"]})).status_code == 200
    for _ in range(200):
        status = (await client.get("/api/undo")).json()
        if not status["running"]:
            break
        await asyncio.sleep(0.02)
    assert [r["outcome"] for r in status["report"]] == ["undone", "undone"]
    assert bank.refunds == {}


async def test_the_plan_stops_where_something_is_unclear(web, bank):
    client, e = web
    old, unclear, new = (add(e, "sending", {"charge": "c1", "amount": n}, n=n) for n in (1, 2, 3))
    e.journal.move(old, "done", owner=None, value=bank._pay("c1", 1, ""))
    e.journal.move(unclear, "unknown", owner=None)
    e.journal.move(new, "done", owner=None, value=bank._pay("c1", 3, ""))
    steps = (await client.get("/api/sessions/r/undo")).json()["steps"]
    assert [s["plan"] for s in steps] == ["undo", "stops", "not_reached"]


async def test_protection(web):
    client, e = web
    dead = type(e.config.servers["bank"])(command="/does/not/exist")
    e.config.servers["dead"] = dead
    servers = (await client.get("/api/tools")).json()["servers"]
    tools = {t["tool"]: t for t in servers[0]["tools"]}
    assert not tools["bank.list_refunds"]["writes"]
    assert tools["bank.refund"]["asks"] == ["amount is over 100"]
    assert tools["bank.refund"]["look_works"] is True
    assert tools["bank.keyed_refund"]["looks_with"] is None
    assert [t["writes"] for t in servers[0]["tools"]] == sorted(
        (t["writes"] for t in servers[0]["tools"]), reverse=True
    )
