"""The commands and the gateway as real processes."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

import pytest
import yaml
from mcp import Client, StdioServerParameters

from undotrail.demo.run import config as demo_config
from undotrail.journal import Journal
from undotrail.upstream import text_of

ME = [sys.executable, "-m", "undotrail"]


def cli(folder, *args, ok=True):
    p = subprocess.run([*ME, *args], cwd=folder, capture_output=True, text=True, timeout=60)
    assert (p.returncode == 0) == ok, p.stdout + p.stderr
    return p.stdout + p.stderr


@pytest.fixture
def folder(tmp_path):
    raw = demo_config(tmp_path, "drop_after").model_dump(exclude_defaults=True)
    raw["tools"]["bank.refund"]["approve"] = {"amount": {"gt": 1000}}
    (tmp_path / "undotrail.yaml").write_text(yaml.safe_dump(raw))
    return tmp_path


def refunds(folder):
    return sqlite3.connect(folder / "bank.db").execute("SELECT amount FROM refunds").fetchall()


async def test_the_whole_way(folder):
    agent = StdioServerParameters(command=ME[0], args=[*ME[1:], "run"], cwd=folder)
    async with Client(agent) as a:
        paid = await a.call_tool("refund", {"charge": "c1", "amount": 5})  # the bank dies after paying
        assert not paid.is_error
        big = await a.call_tool("refund", {"charge": "c1", "amount": 5000})
        waiting = text_of(big)
        assert "approve" in waiting
        action = json.loads(cli(folder, "log", "--state", "waiting", "--json"))[0]
        assert "approved" in cli(folder, "approve", action["id"][:6])
        assert not (await a.call_tool("refund", {"charge": "c1", "amount": 5000})).is_error
    assert refunds(folder) == [(5,), (5000,)]

    assert "it is there" in cli(folder, "log")
    assert "sending" in cli(folder, "show", action["id"])
    assert "sure" not in cli(folder, "undo", "--run", action["run"], "--yes")
    assert refunds(folder) == []
    assert "can't be undone: it is undone" in cli(folder, "undo", action["id"], "--yes", ok=False)


def test_check_finds_wrong_rules(folder):
    out = cli(folder, "check")
    assert "checks lost answers, can be undone, sometimes asks you" in out
    raw = yaml.safe_load((folder / "undotrail.yaml").read_text())
    raw["tools"]["bank.refund"]["undo"]["tool"] = "unrefund"
    raw["tools"]["bank.refnd"] = {}
    (folder / "undotrail.yaml").write_text(yaml.safe_dump(raw))
    out = cli(folder, "check", ok=False)
    assert "needs unrefund" in out
    assert "needs refnd" in out


def test_init(tmp_path):
    cli(tmp_path, "init")
    assert (tmp_path / "undotrail.yaml").stat().st_mode & 0o077 == 0
    assert "refund" in cli(tmp_path, "check")
    assert "exists already" in cli(tmp_path, "init", ok=False)
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers": {"gh": {"type": "stdio", "command": "x", "env": {"K": "v"}},'
        ' "undotrail": {"command": "y"}}}'
    )
    cli(tmp_path, "-c", "b.yaml", "init", "--from", ".mcp.json")
    made = yaml.safe_load((tmp_path / "b.yaml").read_text())
    assert made["servers"] == {"gh": {"command": "x", "env": {"K": "v"}}}


def test_the_journal_is_private(folder):
    cli(folder, "log")
    assert (folder / "journal.db").stat().st_mode & 0o077 == 0


def test_errors_are_readable(tmp_path):
    out = cli(tmp_path, "log", ok=False)
    assert "undotrail init" in out
    assert "Traceback" not in out


def test_the_demo_shows_what_the_readme_says(tmp_path):
    out = cli(tmp_path, "demo")
    before, after = out.split("With undotrail")
    assert "2 refunds, 1000 paid" in before
    assert after.count("1 refund, 500 paid") == 2
    assert "0 refunds, 0 paid" in after


def test_decisions_from_the_terminal(folder):
    journal = Journal(folder / "journal.db")
    ids = [
        journal.claim(
            run="r", server="bank", tool="refund", args={}, fingerprint=s, state=s, owner=None, window=0
        )[0].id
        for s in ("waiting", "unknown", "done")
    ]  # fmt: skip
    assert "denied" in cli(folder, "deny", ids[0])
    assert "is denied, not waiting" in cli(folder, "approve", ids[0], ok=False)
    assert "failed" in cli(folder, "resolve", ids[1], "nothing")
    assert "no action starts with 'zz'" in cli(folder, "show", "zz", ok=False)
    assert "pass the id" in cli(folder, "undo", ok=False)
    assert [journal.get(i).state for i in ids] == ["denied", "failed", "done"]
    journal.close()
