from __future__ import annotations

import httpx2
import pytest

from undotrail.ui import app


@pytest.fixture
async def web(make, journal, bank):
    e = make(rule=None)
    page = httpx2.ASGITransport(app=app(e.config, journal, "tok", {"bank": bank.server}))
    async with httpx2.AsyncClient(transport=page, base_url="http://test") as client:
        yield client, e, {"X-Token": "tok"}


def add(e, state):
    action, _ = e.journal.claim(
        run="r", server="bank", tool="refund", args={"charge": "<b>x</b>"}, fingerprint=state, state=state,
        owner=None, window=0,
    )  # fmt: skip
    return action


async def test_nothing_without_the_token(web):
    client, e, _ = web
    a = add(e, "waiting")
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/api/actions")).status_code == 403
    assert (await client.post(f"/api/actions/{a.id}/approve", headers={"X-Token": "bad"})).status_code == 403
    assert e.journal.get(a.id).state == "waiting"


async def test_decisions(web):
    client, e, ok = web
    a, b, c = add(e, "waiting"), add(e, "unknown"), add(e, "sending")
    e.journal.move(c, "done", owner=None, value={"id": 1})
    rows = {r["id"]: r for r in (await client.get("/api/actions", headers=ok)).json()}
    assert rows[c.id]["can_undo"] and not rows[a.id]["can_undo"]
    assert (await client.post(f"/api/actions/{a.id}/approve", headers=ok)).json() == {"ok": True}
    assert (await client.post(f"/api/actions/{a.id}/approve", headers=ok)).status_code == 409
    assert (await client.post(f"/api/actions/{b.id}/happened", headers=ok)).status_code == 200
    assert (await client.post(f"/api/actions/{b.id}/explode", headers=ok)).status_code == 404
    assert (await client.post("/api/actions/none/deny", headers=ok)).status_code == 404
    assert [e.journal.get(x.id).state for x in (a, b)] == ["approved", "done"]


async def test_undo_from_the_page(web, bank):
    client, e, ok = web
    item = bank._pay("c1", 5, "")
    a = add(e, "sending")
    e.journal.move(a, "done", owner=None, value=item)
    assert (await client.post(f"/api/actions/{a.id}/undo", headers=ok)).json() == {"ok": True}
    assert bank.refunds == {}
    assert (await client.post(f"/api/actions/{a.id}/undo", headers=ok)).status_code == 409
