"""`undotrail demo`: the same agent and the same broken payment service, without and with undotrail."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp.shared.exceptions import MCPError

from ..engine import Engine
from ..journal import Journal
from ..policy import Config
from ..server import answer
from ..upstream import text_of

CHARGE = {"charge": "ch_42", "amount": 500}


def config(folder: Path, faults: str) -> Config:
    return Config.model_validate(
        {
            "journal": str(folder / "journal.db"),
            "settle": 0.2,
            "servers": {
                "bank": {
                    "command": sys.executable,
                    "args": ["-m", "undotrail.demo.bank"],
                    "env": {"BANK_DB": str(folder / "bank.db"), "BANK_FAULTS": faults},
                }
            },
            "tools": {
                "bank.refund": {
                    "send": {"note": "{{marker}}"},
                    "verify": {
                        "tool": "list_refunds",
                        "args": {"charge": "{{args.charge}}"},
                        "find": "refunds",
                        "match": {"note": "{{marker}}"},
                    },
                    "undo": {"tool": "cancel_refund", "args": {"id": "{{result.id}}"}},
                },
                "bank.cancel_refund": {
                    "verify": {
                        "tool": "get_refund",
                        "args": {"id": "{{args.id}}"},
                        "missing_error": "no refund",
                        "gone": True,
                    }
                },
            },
        }
    )


def paid(folder: Path) -> str:
    rows = sqlite3.connect(folder / "bank.db").execute("SELECT amount FROM refunds").fetchall()
    return f"{len(rows)} refund{'' if len(rows) == 1 else 's'}, {sum(r[0] for r in rows)} paid"


async def without(folder: Path) -> None:
    server = config(folder, "drop_after").servers["bank"]
    params = StdioServerParameters(command=server.command or "", args=server.args, env=server.env)
    for attempt in (1, 2):
        try:
            async with Client(params) as client:
                await client.session.call_tool("refund", CHARGE, read_timeout_seconds=20)
            print(f"  agent: refund 500, try {attempt} ... ok")
            return
        except (MCPError, ExceptionGroup):
            print(f"  agent: refund 500, try {attempt} ... connection lost. Did it work? No idea, so I try again.")


async def main() -> None:
    print("A customer is owed 500. The payment service pays it, but dies before it can say so.\n")
    with tempfile.TemporaryDirectory() as tmp:
        plain, safe = Path(tmp) / "plain", Path(tmp) / "safe"
        plain.mkdir()
        safe.mkdir()
        print("Without undotrail")
        await without(plain)
        print(f"  bank:  {paid(plain)}   <- paid twice\n")

        print("With undotrail")
        journal = Journal(safe / "journal.db")
        async with Engine(config(safe, "drop_after"), journal) as engine:
            outcome = await engine.write("bank", "refund", CHARGE)
            print("  agent: refund 500 ... ok")
            print(f"  trail: {outcome.action.note}")
            print(f"  bank:  {paid(safe)}")
            again = await engine.write("bank", "refund", CHARGE)
            print("  agent: refund 500, asked again")
            print(f"  trail: {text_of(answer(again)).splitlines()[-1].removeprefix('[undotrail] ')[:77]}...")
            print(f"  bank:  {paid(safe)}")
            await engine.undo(outcome.action, by_person=True)
            print("  you:   undotrail undo")
            print(f"  bank:  {paid(safe)}")
        journal.close()
