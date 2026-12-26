"""Rough conditions: a full disk, a busy or broken journal, odd data, a server that comes and goes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
import yaml
from conftest import RULE
from mcp import Client, StdioServerParameters

from undotrail.demo.run import config as demo_config
from undotrail.engine import fingerprint
from undotrail.journal import Journal
from undotrail.server import Gateway
from undotrail.upstream import text_of

PAY = {"charge": "c1", "amount": 5}

# -- the journal --


async def test_if_the_intent_cannot_be_written_nothing_is_sent(bank, make, monkeypatch):
    async with make() as e:

        def full(*_a, **_k):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(e.journal, "claim", full)
        async with Client(Gateway(e).server) as agent:
            with contextlib.suppress(Exception):
                assert (await agent.call_tool("refund", PAY)).is_error
    assert bank.calls == 0


async def test_if_the_answer_cannot_be_written_it_is_found_later(bank, make, monkeypatch):
    async with make() as e:
        move = e.journal.move

        def full(action, to, **kwargs):
            if to == "done":
                raise sqlite3.OperationalError("database or disk is full")
            return move(action, to, **kwargs)

        monkeypatch.setattr(e.journal, "move", full)
        with pytest.raises(sqlite3.OperationalError):
            await e.write("bank", "refund", PAY)
        monkeypatch.setattr(e.journal, "move", move)  # there is space again
        out = await e.write("bank", "refund", PAY)
    assert (out.action.state, bank.calls) == ("done", 1)


async def test_a_journal_that_is_busy_for_a_moment_is_waited_for(bank, make, journal):
    async with make() as e:
        other = sqlite3.connect(journal.path, isolation_level=None, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        threading.Timer(0.3, lambda: other.execute("COMMIT")).start()
        assert (await e.write("bank", "refund", PAY)).action.state == "done"
        other.close()


def test_a_broken_or_newer_journal_is_reported(tmp_path):
    (tmp_path / "undotrail.yaml").write_text("servers: {a: {command: x}}\njournal: j.db\n")

    def log():
        p = subprocess.run(
            [sys.executable, "-m", "undotrail", "log"], cwd=tmp_path, capture_output=True, text=True, timeout=60
        )
        assert p.returncode
        assert "Traceback" not in p.stderr
        return p.stderr

    (tmp_path / "j.db").write_text("this is not a database, " * 100)
    assert "journal" in log()
    (tmp_path / "j.db").unlink()
    con = sqlite3.connect(tmp_path / "j.db")
    con.execute("PRAGMA user_version=99")
    con.close()
    assert "newer undotrail" in log()


# -- time --


@pytest.mark.parametrize("hours", [-48, 48])
async def test_the_clock_jumps_while_a_call_is_running(bank, make, monkeypatch, hours):
    real = time.time
    bank.delay = 0.2
    async with make() as e:
        call = asyncio.create_task(e.write("bank", "refund", PAY))
        await asyncio.sleep(0.05)
        monkeypatch.setattr(time, "time", lambda: real() + hours * 3600)
        await e.recover()
        assert (await call).action.state == "done"
    assert bank.calls == 1


async def test_a_laptop_that_slept_does_not_redo_the_call(bank, make, journal):
    """Another gateway takes over after the lease ran out. The sleeper wakes up and finds that it's settled."""
    bank.delay = 0.3
    async with make() as sleeper:
        call = asyncio.create_task(sleeper.write("bank", "refund", PAY))
        await asyncio.sleep(0.05)
        action = journal.recent()[0]
        bank._pay("c1", 5, action.marker)  # it did arrive
        journal.leave(sleeper.owner)  # and then the lid was closed
        async with make() as other:
            await other.recover()
        assert journal.get(action.id).state == "done"
        assert (await call).action.state == "done"
    assert journal.get(action.id).note == "cut off, but it is there"


# -- odd data --

ODD = [
    {"charge": "c1", "amount": 5, "note": ""},
    {"charge": "🧾 ünï\u202e\x00\n\"'\\", "amount": 1},
    {"charge": "\ud800", "amount": 1},  # half a character, which JSON can carry
    {"charge": "'; DROP TABLE actions; --", "amount": 1},
    {"charge": "{{result.id}} {{marker}}", "amount": 1},
    {"charge": "x" * 1_000_000, "amount": 1},
    {"charge": "c1", "amount": 2**63},
]


@pytest.mark.parametrize("args", ODD, ids=range(len(ODD)))
async def test_odd_arguments(bank, make, args):
    async with make(rule=RULE | {"send": {}}) as e:
        first = await e.write("bank", "refund", args)
        second = await e.write("bank", "refund", args)
    assert first.action.state in ("done", "failed", "unknown")
    assert bank.calls <= 1 or first.action.state == "failed"
    assert second.action.args == first.action.args


def test_the_same_call_in_other_words():
    def fp(args, identity=None):
        return fingerprint("s", "t", args, identity, "")

    assert fp({"a": 5, "b": [1.0]}) == fp({"b": [1], "a": 5.0})
    assert fp({"a": 5}) != fp({"a": "5"})
    assert fp({"a": 1}) != fp({"a": True})
    assert fp({"a": 5.5}) != fp({"a": 5})
    assert fp({"a": float("inf")}) != fp({"a": float("nan")})


async def test_the_agent_sends_nonsense_to_our_own_tools(bank, make):
    async with make() as e, Client(Gateway(e).server) as agent:
        for args in ({}, {"action_id": ""}, {"action_id": 5}, {"action_id": "%"}, {"whole_run": "yes"}):
            await agent.call_tool("undotrail_undo", args)
        for args in ({"limit": -1}, {"limit": 0}, {"limit": 10**9}):
            assert not (await agent.call_tool("undotrail_history", args)).is_error
        assert (await agent.call_tool("undotrail_history", {"limit": "many"})).is_error


# -- the server --


async def test_a_look_that_finds_something_of_another_shape(bank, make):
    bank.faults = ["error_after"]
    rule = RULE | {"verify": RULE["verify"] | {"find": "nothing.here"}}
    async with make(rule=rule) as e:
        assert (await e.write("bank", "refund", PAY)).action.state == "unknown"


async def test_the_settings_no_longer_match_the_journal(bank, make, journal):
    """Rules change between sessions. What was done then must not break what is asked now."""
    async with make() as e:
        done = (await e.write("bank", "refund", PAY)).action
    async with make(rule={}) as e:
        assert (await e.write("bank", "refund", PAY)).repeat
        assert e.why_not_undo(done) == "its tool has no undo rule"
    async with make(rule=RULE | {"undo": {"tool": "cancel_refund", "args": {"id": "{{result.gone}}"}}}) as e:
        report = await e.undo_all([done])
        assert "has no value" in report[0][1]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_a_server_over_http_that_restarts(tmp_path):
    port = free_port()

    def start(faults):
        env = os.environ | {"BANK_DB": str(tmp_path / "bank.db"), "BANK_FAULTS": faults}
        p = subprocess.Popen([sys.executable, "-m", "undotrail.demo.bank", str(port)], env=env, stderr=-3)
        for _ in range(200):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.1):
                return p
            time.sleep(0.05)
        raise RuntimeError("the bank didn't start")

    from undotrail.engine import Engine

    config = demo_config(tmp_path, "")
    config.servers["bank"] = type(config.servers["bank"])(url=f"http://127.0.0.1:{port}/mcp")
    journal = Journal(tmp_path / "journal.db")
    server = await asyncio.to_thread(start, "ok,drop_after")
    try:
        async with Engine(config, journal) as e:
            assert (await e.write("bank", "refund", {"charge": "a", "amount": 1})).action.state == "done"
            lost = (await e.write("bank", "refund", {"charge": "b", "amount": 1})).action  # and it is gone
            assert lost.state == "unknown"
            server.wait()
            server = await asyncio.to_thread(start, "")
            back = (await e.write("bank", "refund", {"charge": "b", "amount": 1})).action
            assert (back.id, back.state) == (lost.id, "done")
            assert (await e.write("bank", "refund", {"charge": "c", "amount": 1})).action.state == "done"
    finally:
        server.kill()
        server.wait()
        journal.close()
    rows = sqlite3.connect(tmp_path / "bank.db").execute("SELECT charge FROM refunds").fetchall()
    assert sorted(rows) == [("a",), ("b",), ("c",)]


async def test_many_gateways_and_kills_at_once(tmp_path):
    """Four agents want the same three refunds at the same time, while their gateways are being killed."""
    raw = demo_config(tmp_path, "").model_dump(exclude_defaults=True) | {"lease": 1}
    raw["servers"]["bank"]["env"]["BANK_DELAY"] = "0.05"
    (tmp_path / "undotrail.yaml").write_text(yaml.safe_dump(raw))

    async def agent(n):
        rng = random.Random(n)
        pid = tmp_path / f"{n}.pid"
        me = f'echo $$ > "{pid}"; exec "{sys.executable}" -m undotrail run'
        params = StdioServerParameters(command="/bin/sh", args=["-c", me], cwd=tmp_path)
        for charge in ("a", "b", "c"):
            for attempt in range(10):
                with contextlib.suppress(Exception):
                    async with Client(params) as c:
                        if attempt == 0 and n < 2:
                            delay = rng.uniform(0, 0.3)
                            asyncio.get_running_loop().call_later(
                                delay, lambda: os.kill(int(pid.read_text()), signal.SIGKILL)
                            )
                        out = await c.session.call_tool(
                            "refund", {"charge": charge, "amount": 1}, read_timeout_seconds=30
                        )
                        assert "unclear" not in text_of(out)
                        if not out.is_error:
                            break
            else:
                raise AssertionError(f"agent {n} never got {charge} through")

    await asyncio.gather(*(agent(n) for n in range(4)))
    rows = (
        sqlite3.connect(tmp_path / "bank.db").execute("SELECT charge, COUNT(*) FROM refunds GROUP BY 1").fetchall()
    )
    assert rows == [("a", 1), ("b", 1), ("c", 1)]
    states = {a.state for a in Journal(tmp_path / "journal.db").recent()}
    assert "sending" not in states
    assert json.dumps(sorted(states))
