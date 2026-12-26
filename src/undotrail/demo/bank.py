"""An MCP server that pays refunds from a file. It can break in the ways that real services do.

BANK_DB     the file with the refunds
BANK_FAULTS what goes wrong, one entry for each refund call, separated by commas:
            ok | drop_after (does it, then dies) | drop_before | error_after | hang_after | reject
BANK_DELAY  seconds before and after the work
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

READ = ToolAnnotations(read_only_hint=True)
server = MCPServer("bank")


def db() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ["BANK_DB"], timeout=30, isolation_level=None)
    con.execute("CREATE TABLE IF NOT EXISTS refunds (id INTEGER PRIMARY KEY, charge TEXT, amount INT, note TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS calls (n INTEGER PRIMARY KEY)")
    return con


@server.tool()
def refund(charge: str, amount: int, note: str = "") -> dict[str, Any]:
    """Pay money back for a charge."""
    con = db()
    n = con.execute("INSERT INTO calls DEFAULT VALUES").lastrowid or 1
    plan = [f for f in os.environ.get("BANK_FAULTS", "").split(",") if f]
    fault = plan[n - 1] if n <= len(plan) else "ok"
    delay = float(os.environ.get("BANK_DELAY", "0"))
    if amount <= 0 or fault == "reject":
        raise ToolError("amount must be positive")
    time.sleep(delay)
    if fault == "drop_before":
        os._exit(1)
    row = con.execute(
        "INSERT INTO refunds (charge, amount, note) VALUES (?, ?, ?)", (charge, amount, note)
    ).lastrowid
    if fault == "drop_after":
        os._exit(1)
    if fault == "error_after":
        raise ToolError("503 Service Unavailable")
    if fault == "hang_after":
        time.sleep(3600)
    time.sleep(delay)
    return {"id": row, "charge": charge, "amount": amount, "note": note}


@server.tool(annotations=READ)
def list_refunds(charge: str) -> dict[str, Any]:
    """List the refunds of a charge."""
    rows = db().execute("SELECT id, charge, amount, note FROM refunds WHERE charge = ?", (charge,)).fetchall()
    return {"refunds": [dict(zip(("id", "charge", "amount", "note"), r, strict=True)) for r in rows]}


@server.tool(annotations=READ)
def get_refund(id: int) -> dict[str, Any]:
    """Look at one refund."""
    row = db().execute("SELECT id, charge, amount, note FROM refunds WHERE id = ?", (id,)).fetchone()
    if not row:
        raise ToolError(f"no refund {id}")
    return dict(zip(("id", "charge", "amount", "note"), row, strict=True))


@server.tool()
def cancel_refund(id: int) -> dict[str, Any]:
    """Take a refund back."""
    if not db().execute("DELETE FROM refunds WHERE id = ?", (id,)).rowcount:
        raise ToolError(f"no refund {id}")
    return {"id": id, "cancelled": True}


if __name__ == "__main__":
    if len(sys.argv) > 1:
        server.run("streamable-http", port=int(sys.argv[1]))
    else:
        server.run()
