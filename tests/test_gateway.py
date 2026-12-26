"""The gateway as an agent sees it."""

from __future__ import annotations

import json

from conftest import RULE
from mcp import Client

from undotrail.server import Gateway
from undotrail.upstream import text_of

PAY = {"charge": "c1", "amount": 5}


async def test_tools_and_calls(bank, make):
    async with make() as e, Client(Gateway(e).server) as agent:
        tools = {t.name: t for t in (await agent.list_tools()).tools}
        assert set(tools) == {
            "refund", "keyed_refund", "cancel_refund", "list_refunds", "get_refund",
            "undotrail_history", "undotrail_undo",
        }  # fmt: skip
        assert "_again" in tools["refund"].input_schema["properties"]
        assert "_again" not in tools["list_refunds"].input_schema["properties"]

        first = await agent.call_tool("refund", PAY)
        assert not first.is_error
        assert first.structured_content["id"] == 1
        second = await agent.call_tool("refund", PAY)
        assert "didn't run again" in text_of(second)
        assert second.structured_content == first.structured_content
        await agent.call_tool("refund", PAY | {"_again": "really"})
        assert len(bank.refunds) == 2
        assert len((await agent.call_tool("list_refunds", {"charge": "c1"})).structured_content["refunds"]) == 2

        history = json.loads(text_of(await agent.call_tool("undotrail_history", {})))
        assert [a["state"] for a in history] == ["done", "done"]
        undone = await agent.call_tool("undotrail_undo", {"whole_run": True})
        assert not undone.is_error
        assert bank.refunds == {}


async def test_the_agent_does_not_see_what_we_fill_in(bank, make):
    keyed = {"bank.keyed_refund": {"send": {"key": "{{key}}"}}}
    async with make(tools=keyed) as e, Client(Gateway(e).server) as agent:
        tool = next(t for t in (await agent.list_tools()).tools if t.name == "keyed_refund")
        assert "key" not in tool.input_schema["properties"]
        assert "key" not in tool.input_schema["required"]
        assert not (await agent.call_tool("keyed_refund", PAY)).is_error
    assert len(next(iter(bank.keys))) == 16


async def test_what_the_agent_reads_when_it_did_not_work(bank, make):
    async with make(rule=RULE | {"approve": {"amount": {"gt": 100}}}) as e, Client(Gateway(e).server) as agent:
        waiting = await agent.call_tool("refund", {"charge": "c1", "amount": 500})
        assert waiting.is_error
        assert "undotrail approve" in text_of(waiting)
        bank.faults = ["reject"]
        refused = await agent.call_tool("refund", PAY)
        assert refused.is_error
        assert "amount is too high" in text_of(refused)
        assert "safe to call again" in text_of(refused)
        bank.faults, bank.look_faults = ["error_after"], ["down"] * 3
        unclear = await agent.call_tool("refund", PAY)
        assert "unclear" in text_of(unclear)
        assert "undotrail resolve" in text_of(unclear)
        wrong = await agent.call_tool("undotrail_undo", {"action_id": "zzz"})
        assert wrong.is_error


async def test_several_servers_get_a_prefix(bank, make):
    async with make() as e:
        e.upstreams["other"] = type(e.upstreams["bank"])("other", bank.server)
        async with Client(Gateway(e).server) as agent:
            names = {t.name for t in (await agent.list_tools()).tools}
            assert {"bank__refund", "other__refund"} <= names
            await agent.call_tool("bank__refund", PAY)
            assert (await agent.call_tool("nope__refund", PAY)).is_error
    assert len(bank.refunds) == 1


async def test_a_server_that_is_down_does_not_hide_the_others(bank, make):
    async with make() as e:
        dead = type(e.config.servers["bank"])(command="/does/not/exist")
        e.upstreams["dead"] = type(e.upstreams["bank"])("dead", dead)
        async with Client(Gateway(e).server) as agent:
            assert "bank__refund" in {t.name for t in (await agent.list_tools()).tools}
