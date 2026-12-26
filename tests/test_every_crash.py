"""Crash at every step, in combination with every way in which the server can fail.

A "step" is each write to the journal and each call to the server, before and after it. For every scenario we first
count the steps, and then run it again once for each of them, dying there. Then a new process comes up, and the
agent makes the same call until it gets a clear answer. In the end the money must have moved exactly once.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

import pytest
from conftest import CANCEL, RULE, Bank

from undotrail.engine import Engine
from undotrail.journal import Journal
from undotrail.policy import Config

PAY = {"charge": "c1", "amount": 5}
FAULTS = [
    "ok",
    "error_before",
    "error_after",
    "crash_before",
    "crash_after",
    "hang_before",
    "hang_after",
    "reject",
]


class Died(BaseException):
    """The process is gone. Not an Exception, so nothing in the code can catch it by accident."""


class Mortal:
    """Counts the steps of an engine, and dies at one of them. After that, nothing it does has any effect."""

    def __init__(self, engine: Engine, die_at: int | None) -> None:
        self.engine, self.die_at, self.steps, self.dead = engine, die_at, 0, asyncio.Event()
        journal, bank = engine.journal, engine.upstreams["bank"]
        for obj, name in ((journal, "claim"), (journal, "move")):
            setattr(obj, name, self.wrap(getattr(obj, name)))
        call = bank.call

        async def mortal_call(*args: Any) -> Any:
            self.step()
            result = await call(*args)
            self.step()
            return result

        bank.call = mortal_call  # type: ignore[method-assign]

    def step(self) -> None:
        if self.dead.is_set():
            raise Died
        self.steps += 1
        if self.steps == self.die_at:
            self.dead.set()
            raise Died

    def wrap(self, f: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            self.step()
            result = f(*args, **kwargs)
            self.step()
            return result

        return wrapped


def engine(bank: Bank, path: Any, rule: dict[str, Any], **settings: Any) -> Engine:
    config = Config.model_validate(
        {
            "servers": {"bank": {"command": "unused"}},
            "tools": {"bank.refund": rule, "bank.cancel_refund": CANCEL},
            "timeout": 0.05, "settle": 0.0, "lease": 0.05, "retries": 1, **settings,
        }
    )  # fmt: skip
    return Engine(config, Journal(path), {"bank": bank.server})


async def life(
    bank: Bank, path: Any, tool: str, rule: dict[str, Any], die_at: int | None, undo: bool
) -> tuple[int, bool]:
    """One process: makes the call, and maybe undoes it. Returns its steps, and whether it got through."""
    e = engine(bank, path, rule)
    mortal = Mortal(e, die_at)
    e.journal.renew(e.owner, 0.05)
    work = asyncio.create_task(e.write("bank", tool, PAY))
    dead = asyncio.create_task(mortal.dead.wait())
    finished = False
    try:
        await asyncio.wait([work, dead], return_when=asyncio.FIRST_COMPLETED)
        if not mortal.dead.is_set():
            action = work.result().action
            finished = action.state == "done"
            if finished and undo:
                await e.undo(action)
                now = Journal(path)
                finished = now.get(action.id).state == "undone"
                now.close()
    except Died:
        finished = False
    for t in (work, dead, *e._tasks):
        t.cancel()
    await asyncio.gather(work, dead, *e._tasks, return_exceptions=True)
    await e.upstreams["bank"].close()
    e.journal.close()
    return mortal.steps, finished


async def scenario(
    tmp_path: Any, tool: str, rule: dict[str, Any], faults: list[str], undo: bool = False, cancel: str = "ok"
) -> None:
    async def play(die_at: int | None, name: str) -> int:
        bank = Bank()
        bank.faults, bank.cancel_faults = list(faults), [cancel]
        path = tmp_path / f"{name}.db"
        steps, through = await life(bank, path, tool, rule, die_at, undo)
        for _ in range(6):
            if through:
                break
            await asyncio.sleep(0.06)  # until the lease of the dead process has run out
            if undo and (done := [a for a in _all(path) if a.state == "done" and not a.undoes]):
                e = engine(bank, path, rule)
                async with e:
                    through = (await e.undo(done[0])).action.state == "done"
                e.journal.close()
            elif undo and any(a.state == "undone" for a in _all(path)):
                through = True
            else:
                _, through = await life(bank, path, tool, rule, None, undo)
        where = f"dying at step {die_at} of {tool} with {faults}"
        assert through, f"never got through, {where}: {[(a.state, a.note) for a in _all(path)]}"
        assert len(bank.refunds) == (0 if undo else 1), f"{len(bank.refunds)} refunds, {where}"
        return steps

    total = await play(None, "whole")
    await asyncio.gather(*(play(n, str(n)) for n in range(1, total + 1)))


def _all(path: Any) -> list[Any]:
    journal = Journal(path)
    try:
        return journal.recent(limit=100)
    finally:
        journal.close()


@pytest.mark.parametrize("faults", list(itertools.product(FAULTS, ["ok", "error_after", "crash_before"])))
async def test_exactly_once_when_we_can_look(tmp_path, faults):
    await scenario(tmp_path, "refund", RULE, list(faults))


@pytest.mark.parametrize("fault", ["ok", "error_after"])
@pytest.mark.parametrize("cancel", ["ok", "error_before", "error_after"])
async def test_exactly_undone(tmp_path, fault, cancel):
    await scenario(tmp_path, "refund", RULE, [fault], undo=True, cancel=cancel)
