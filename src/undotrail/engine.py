"""Decides what happens to each call. docs/DESIGN.md describes the states and the promises."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

import mcp_types as types

from . import policy
from .journal import Action, Journal
from .policy import Config, PolicyError, Rule
from .upstream import BROKE, NotSent, Unclear, Upstream, text_of

log = logging.getLogger("undotrail")
POLL = 0.1
T = TypeVar("T")
Look = Literal["there", "absent", "unknown"]


@dataclass(frozen=True)
class Outcome:
    """What became of a call. `repeat` means that this is the saved answer of an earlier, identical call."""

    action: Action
    repeat: bool


def fingerprint(server: str, tool: str, args: Mapping[str, Any], identity: list[str] | None, again: str) -> str:
    if identity is not None:
        args = {k: v for k, v in args.items() if k in identity}
    raw = json.dumps([server, tool, _plain(args), again], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _plain(value: Any) -> Any:
    """5.0 and 5 are the same number in JSON, and a model may write either when it tries again."""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def value_of(result: types.CallToolResult) -> Any:
    """The data in a result, for rules to read: structured content, or JSON in the text, or the text."""
    if result.structured_content is not None:
        return result.structured_content
    text = text_of(result)
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text}


class Engine:
    def __init__(self, config: Config, journal: Journal, targets: Mapping[str, Any] | None = None) -> None:
        self.config = config
        self.journal = journal
        self.run = uuid.uuid4().hex[:8]
        self.owner = uuid.uuid4().hex
        self.upstreams = {n: Upstream(n, t) for n, t in (targets or config.servers).items()}
        self._busy: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._beat: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Engine:
        self.journal.renew(self.owner, self.config.lease)
        self._beat = asyncio.create_task(self._heartbeat())
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._tasks:  # let calls that are on their way finish and be written down
            await asyncio.wait(self._tasks, timeout=10)
        if self._beat:
            self._beat.cancel()
        await asyncio.gather(*(u.close() for u in self.upstreams.values()))
        self.journal.leave(self.owner)

    async def _heartbeat(self) -> None:
        checked = 0.0
        while True:
            try:
                self.journal.renew(self.owner, self.config.lease)
                if time.monotonic() - checked >= self.config.lease:
                    checked = time.monotonic()
                    self._spawn(self.recover())
            except Exception:
                log.exception("couldn't renew the lease")
            await asyncio.sleep(self.config.lease / 4)

    def _spawn(self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- calls --------------------------------------------------------------------------------------------

    def is_write(self, server: str, tool: str) -> bool:
        """What the config says, or else what the server says. A tool that nobody describes counts as a write."""
        rule = self.config.rule(server, tool)
        if rule.kind:
            return rule.kind == "write"
        if rule.send or rule.verify or rule.undo or rule.approve:
            return True
        known = self.upstreams[server].tools.get(tool)
        return not (known and known.annotations and known.annotations.read_only_hint)

    async def read(self, server: str, tool: str, args: dict[str, Any]) -> types.CallToolResult:
        timeout = self.config.rule(server, tool).timeout or self.config.timeout
        return await self.upstreams[server].call(tool, args, timeout)

    async def write(self, server: str, tool: str, args: dict[str, Any], again: str = "") -> Outcome:
        rule = self.config.rule(server, tool)
        return await self._start(
            rule,
            server=server,
            tool=tool,
            args=args,
            print_=fingerprint(server, tool, args, rule.identity, again),
            window=self._window(rule, None),
            approval=rule.needs_approval(args),
        )

    def _window(self, rule: Rule, undoes: str | None) -> float | None:
        if undoes:
            return None  # an action is undone at most once, however much later
        return self.config.window if rule.window is None else rule.window

    async def _start(
        self,
        rule: Rule,
        *,
        server: str,
        tool: str,
        args: dict[str, Any],
        print_: str,
        window: float | None,
        approval: bool,
        undoes: str | None = None,
        run: str | None = None,
    ) -> Outcome:
        action, new = self.journal.claim(
            run=run or self.run,
            server=server,
            tool=tool,
            args={k: "[hidden]" if k in rule.redact else v for k, v in args.items()},
            fingerprint=print_,
            state="waiting" if approval else "sending",
            owner=self.owner,
            window=window,
            undoes=undoes,
        )
        if new and action.state == "sending":
            self._busy.add(action.id)
        # In a task of its own: an agent that hangs up mustn't stop us from writing down what happened.
        return await asyncio.shield(self._spawn(self._drive(action, args, new)))

    async def _drive(self, action: Action, args: dict[str, Any], new: bool) -> Outcome:
        """Take an action as far as it goes now."""
        repeat = not new
        rule = self.config.rule(action.server, action.tool)
        started = time.monotonic()
        patience = (rule.timeout or self.config.timeout) + self.config.settle
        looked = False
        while True:
            waited = time.monotonic() - started
            if action.state == "sending" and new:
                return Outcome(await self._send(action, args, rule), False)
            if action.state == "approved":
                if self.journal.move(action, "sending", owner=self.owner):
                    self._busy.add(action.id)
                    return Outcome(await self._send(self._now(action), args, rule), False)
            elif action.state == "waiting":
                if waited >= self.config.approval_wait:
                    return Outcome(action, repeat)
                await asyncio.sleep(POLL)
            elif action.state == "sending":  # an identical call is on its way
                if not self._held(action):
                    await self._settle(action)
                    looked = True
                elif waited >= patience:
                    return Outcome(action, True)
                else:
                    await asyncio.sleep(POLL)
            elif action.state == "unknown" and not looked and rule.verify:
                await self._settle(action)
                looked = True
            elif action.state == "failed" and looked:
                # The earlier call turned out to have had no effect, so this one is the first.
                again, new = self.journal.claim(
                    run=self.run,
                    server=action.server,
                    tool=action.tool,
                    args=action.args,
                    fingerprint=action.fingerprint,
                    state="sending",
                    owner=self.owner,
                    window=self._window(rule, action.undoes),
                    undoes=action.undoes,
                )
                if new:
                    self._busy.add(again.id)
                action, repeat, looked = again, not new, False
                continue
            else:
                return Outcome(action, repeat)
            action = self._now(action)

    def _now(self, action: Action) -> Action:
        fresh = self.journal.get(action.id)
        if fresh is None:
            raise RuntimeError(f"{action.id} is gone from the journal")
        return fresh

    def _held(self, action: Action) -> bool:
        """Whether some process is working on this action."""
        if action.owner == self.owner:
            return action.id in self._busy
        return self.journal.alive(action.owner)

    async def _send(self, action: Action, args: dict[str, Any], rule: Rule) -> Action:
        """Send an action that is ours, and look when the answer doesn't settle it."""
        try:
            return await self._send_inner(action, args, rule)
        finally:
            self._busy.discard(action.id)

    async def _send_inner(self, action: Action, args: dict[str, Any], rule: Rule) -> Action:
        mine = self.owner
        try:
            extra = policy.render(rule.send, {"args": args, "marker": action.marker, "key": action.id})
        except PolicyError as e:
            self.journal.move(action, "failed", owner=mine, note=f"not sent: the rule doesn't fit: {e}")
            return self._now(action)
        timeout = rule.timeout or self.config.timeout
        doubt = ""  # why an earlier try may have had an effect after all
        for left in range(self.config.retries, -1, -1):
            if not self.journal.move(action, "sending", owner=mine, note="sending", sent=True):
                return self._now(action)  # somebody else decided about it
            action = self._now(action)
            error: types.CallToolResult | None = None
            try:
                result = await self.upstreams[action.server].call(action.tool, {**args, **extra}, timeout)
            except NotSent as e:
                if doubt:
                    self.journal.move(action, "unknown", owner=None, note=f"{doubt}; then: {e}")
                else:
                    self.journal.move(action, "failed", owner=mine, note=str(e))
                return self._now(action)
            except Unclear as e:
                why = str(e)
            else:
                if not result.is_error:
                    self._finish(action, result, value_of(result), "")
                    return self._now(action)
                why, error = text_of(result) or "the tool reported an error", result
                if not BROKE.search(why):
                    # The tool said no. Look anyway if we can: some report an error after the fact.
                    look, item = await self._look(action, args, rule, settle=False)
                    if look == "there":
                        self._finish(action, None, item, f"reported an error, but it is there: {why}")
                    elif look == "unknown" and (rule.verify or doubt):
                        note = f"{doubt}; then: {why}" if doubt else why
                        self.journal.move(action, "unknown", owner=None, note=note)
                    else:
                        self.journal.move(action, "failed", owner=mine, note=why, result=dump(error))
                    return self._now(action)
            log.info("%s %s: unclear: %s", action.name, action.id, why)
            look, item = await self._look(action, args, rule)
            if look == "there":
                self._finish(action, None, item, f"no clear answer ({why}), but it is there")
                return self._now(action)
            if look == "unknown" and not (rule.safe_to_resend and left):
                self.journal.move(action, "unknown", owner=None, note=why)
                return self._now(action)
            doubt = why if look == "unknown" else ""
            if not left:
                note = f"had no effect after {action.attempts} tries: {why}"
                self.journal.move(action, "failed", owner=mine, note=note, result=dump(error))
                return self._now(action)
            await asyncio.sleep(min(0.2 * 2 ** (self.config.retries - left), 5))
        raise AssertionError("unreachable")

    def _finish(self, action: Action, result: types.CallToolResult | None, value: Any, note: str) -> None:
        if result is None:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            result = types.CallToolResult(content=[types.TextContent(type="text", text=text)])
        self.journal.move(action, "done", owner=self.owner, note=note, result=dump(result), value=value)

    # -- looking ------------------------------------------------------------------------------------------

    async def _look(
        self, action: Action, args: Mapping[str, Any], rule: Rule, *, settle: bool = True
    ) -> tuple[Look, Any]:
        """Read whether the action took effect. Absent counts only if it is absent twice, `settle` apart."""
        v = rule.verify
        if not v:
            return "unknown", None
        context = {"args": args, "marker": action.marker, "key": action.id}
        timeout = min(rule.timeout or self.config.timeout, 30)
        failures = absent = 0
        while True:
            try:
                wanted = policy.render(v.match, context)
                result = await self.upstreams[action.server].call(v.tool, policy.render(v.args, context), timeout)
                if result.is_error and not (v.missing_error and re.search(v.missing_error, text_of(result))):
                    raise Unclear(text_of(result))
            except PolicyError as e:
                log.warning("%s: can't look: %s", action.name, e)
                return "unknown", None
            except (NotSent, Unclear) as e:
                failures += 1
                if failures >= 3:
                    log.warning("%s: can't look: %s", action.name, e)
                    return "unknown", None
                await asyncio.sleep(0.3 * failures)
                continue
            items = []
            if not result.is_error:
                items = [value_of(result)]
                if v.find:
                    items = policy.lookup(items[0], v.find)
                    if not isinstance(items, list):
                        log.warning("%s: %s has no list at %r", action.name, v.tool, v.find)
                        return "unknown", None
            found = [item for item in items if policy.matches(item, wanted)]
            if bool(found) != v.gone:
                return "there", found[0] if found else {}
            absent += 1
            if absent == 2 or not settle:
                return "absent", None
            await asyncio.sleep(self.config.settle)

    async def _settle(self, action: Action) -> None:
        """Find out about an action that was cut off or unclear. Never sends it again."""
        if action.id in self._busy:
            return
        self._busy.add(action.id)
        try:
            if not self.journal.move(action, "sending", owner=self.owner, note="looking what became of it"):
                return
            unclear = action.attempts > 0
            action = self._now(action)
            if not unclear:
                self.journal.move(action, "failed", owner=self.owner, note="cut off before it was sent")
                return
            look, item = await self._look(action, action.args, self.config.rule(action.server, action.tool))
            if look == "there":
                self._finish(action, None, item, "cut off, but it is there")
            elif look == "absent":
                self.journal.move(action, "failed", owner=self.owner, note="cut off, and it had no effect")
            else:
                self.journal.move(
                    action, "unknown", owner=None, note="cut off, and nothing shows what became of it"
                )
        finally:
            self._busy.discard(action.id)

    async def recover(self) -> None:
        """Settle what processes that are gone left behind."""
        for action in reversed(self.journal.recent(state="sending", limit=1000)):
            if action.server in self.upstreams and not self._held(action):
                await self._settle(action)

    # -- undo ---------------------------------------------------------------------------------------------

    def why_not_undo(self, action: Action) -> str | None:
        if action.state != "done":
            return f"it is {action.state}, not done"
        if action.undoes:
            return "it is an undo itself"
        if action.server not in self.upstreams:
            return f"the server {action.server} isn't in the config"
        if not self.config.rule(action.server, action.tool).undo:
            return "its tool has no undo rule"
        return None

    async def undo(self, action: Action, *, by_person: bool = False) -> Outcome:
        """Reverse one action. Raises PolicyError if there is no way."""
        reason = self.why_not_undo(action)
        spec = self.config.rule(action.server, action.tool).undo
        if reason or not spec:
            raise PolicyError(f"{action.id} can't be undone: {reason}")
        context = {"args": action.args, "result": action.value, "marker": action.marker, "key": action.id}
        args = policy.render(spec.args, context)
        rule = self.config.rule(action.server, spec.tool)
        for _ in range(2):
            outcome = await self._start(
                rule,
                server=action.server,
                tool=spec.tool,
                args=args,
                print_=f"undo:{action.id}",
                window=None,
                approval=rule.needs_approval(args) and not by_person,
                undoes=action.id,
                run=action.run,
            )
            if not (by_person and outcome.action.state in ("waiting", "denied")):
                break
            self.journal.move(outcome.action, "approved", owner=None, note="approved by undoing it")
        return outcome

    async def undo_all(self, actions: list[Action], *, by_person: bool = False) -> list[tuple[Action, str]]:
        """Reverse several, newest first. Stops where an undo doesn't work; the rest is reported as not tried."""
        report: list[tuple[Action, str]] = []
        stopped = False
        for action in sorted(actions, key=lambda a: a.created, reverse=True):
            if action.undoes or action.state in ("failed", "denied", "undone", "waiting"):
                continue
            if stopped:
                report.append((action, "not tried, because a later step couldn't be undone"))
                continue
            reason = self.why_not_undo(action)
            if reason:
                report.append((action, f"can't be undone: {reason}"))
                stopped = action.state in ("sending", "unknown")
                continue
            try:
                child = (await self.undo(action, by_person=by_person)).action
            except PolicyError as e:
                report.append((action, str(e)))
                stopped = True
                continue
            if child.state == "done":
                report.append((action, "undone"))
            else:
                report.append((action, f"undo is {child.state} ({child.id}): {child.note}".rstrip(": ")))
                stopped = True
        return report


def dump(result: types.CallToolResult | None) -> dict[str, Any] | None:
    return result.model_dump(mode="json", by_alias=True, exclude_none=True) if result else None
