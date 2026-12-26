from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from undotrail.engine import Engine
from undotrail.journal import Journal
from undotrail.policy import Config

READ = ToolAnnotations(read_only_hint=True)
RULE = {
    "send": {"note": "{{marker}}"},
    "verify": {
        "tool": "list_refunds",
        "args": {"charge": "{{args.charge}}"},
        "find": "refunds",
        "match": {"note": "{{marker}}"},
        "trust": True,
    },
    "undo": {"tool": "cancel_refund", "args": {"id": "{{result.id}}"}},
}


CANCEL = {
    "verify": {
        "tool": "get_refund",
        "args": {"id": "{{args.id}}"},
        "missing_error": "no refund",
        "gone": True,
        "trust": True,
    }
}


class Bank:
    """A payment service in this process. `faults` says what goes wrong on each refund call."""

    def __init__(self) -> None:
        self.refunds: dict[int, dict[str, Any]] = {}
        self.calls = 0
        self.faults: list[str] = []
        self.look_faults: list[str] = []
        self.cancel_faults: list[str] = []
        self.keys: dict[str, dict[str, Any]] = {}
        self.delay = 0.0
        self.server = MCPServer("bank")
        self.server.tool()(self.refund)
        self.server.tool()(self.keyed_refund)
        self.server.tool()(self.cancel_refund)
        self.server.tool(annotations=READ)(self.list_refunds)
        self.server.tool(annotations=READ)(self.get_refund)

    def _pay(self, charge: str, amount: int, note: str) -> dict[str, Any]:
        n = len(self.refunds) + 1
        self.refunds[n] = {"id": n, "charge": charge, "amount": amount, "note": note}
        return self.refunds[n]

    async def refund(self, charge: str, amount: int, note: str = "") -> dict[str, Any]:
        self.calls += 1
        fault = self.faults.pop(0) if self.faults else "ok"
        await asyncio.sleep(self.delay)
        if fault == "reject":
            raise ToolError("amount is too high")
        if fault == "error_before":
            raise ToolError("503 Service Unavailable")
        if fault == "crash_before":
            raise RuntimeError("a bug")
        if fault == "hang_before":
            await asyncio.sleep(60)
        item = self._pay(charge, amount, note)
        if fault == "error_after":
            raise ToolError("503 Service Unavailable")
        if fault == "odd_error_after":
            raise ToolError("could not print the receipt")
        if fault == "crash_after":
            raise RuntimeError("a bug")
        if fault == "hang_after":
            await asyncio.sleep(60)
        return item

    async def keyed_refund(self, charge: str, amount: int, key: str) -> dict[str, Any]:
        self.calls += 1
        fault = self.faults.pop(0) if self.faults else "ok"
        if fault == "duplicate_key":
            raise ToolError("this key was used before")
        if key not in self.keys:
            self.keys[key] = self._pay(charge, amount, key)
        if fault == "error_after":
            raise ToolError("503 Service Unavailable")
        return self.keys[key]

    async def list_refunds(self, charge: str) -> dict[str, Any]:
        fault = self.look_faults.pop(0) if self.look_faults else "ok"
        if fault != "ok":
            raise ToolError(fault)
        return {"refunds": [r for r in self.refunds.values() if r["charge"] == charge]}

    async def get_refund(self, id: int) -> dict[str, Any]:
        if id not in self.refunds:
            raise ToolError(f"no refund {id}")
        return self.refunds[id]

    async def cancel_refund(self, id: int) -> dict[str, Any]:
        fault = self.cancel_faults.pop(0) if self.cancel_faults else "ok"
        if fault == "reject" or id not in self.refunds:
            raise ToolError(f"no refund {id}")
        if fault == "error_before":
            raise ToolError("503 Service Unavailable")
        del self.refunds[id]
        if fault == "error_after":
            raise ToolError("503 Service Unavailable")
        return {"id": id}


@pytest.fixture
def bank() -> Bank:
    return Bank()


@pytest.fixture
def journal(tmp_path: Any) -> Any:
    j = Journal(tmp_path / "journal.db")
    yield j
    j.close()


@pytest.fixture
def make(bank: Bank, journal: Journal) -> Callable[..., Engine]:
    """An engine in front of the bank. Rules and settings can be changed for a test."""

    def build(rule: dict[str, Any] | None = None, tools: dict[str, Any] | None = None, **settings: Any) -> Engine:
        config = Config.model_validate(
            {
                "servers": {"bank": {"command": "unused"}},
                "tools": {"bank.refund": RULE if rule is None else rule, **(tools or {})},
                "settle": 0.02,
                "timeout": 0.3,
                "lease": 0.6,
                **settings,
            }
        )
        return Engine(config, journal, {"bank": bank.server})

    return build
