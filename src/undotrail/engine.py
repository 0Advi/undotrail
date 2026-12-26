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
from dataclasses import dataclass, field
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


@dataclass(frozen=True)
class Step:
    """What undoing would do about one action."""

    action: Action
    # undo: it is reversed. cannot: it stays, and the undo goes on. stops: the undo can't go past it.
    # not_reached: it lies behind such a stop. nothing: there is nothing to reverse.
    plan: Literal["undo", "cannot", "stops", "not_reached", "nothing"]
    reason: str = ""
    tool: str = ""
    args: dict[str, Any] = field(default_factory=dict)


def fingerprint(server: str, tool: str, args: Mapping[str, Any], again: str = "") -> str:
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

    def is_write(self, server: str, tool: str, args: Mapping[str, Any] | None = None) -> bool:
        """What the config says, or else what the server says. A tool that nobody describes counts as a write.

        Without arguments: whether it can be one.
        """
        rules = self.config.rules(server, tool) if args is None else [self.config.rule(server, tool, args)]
        if any(r.kind == "write" or r.send or r.verify or r.undo or r.approve for r in rules):
            return True
        if any(r.kind == "read" and (args is not None or not r.when) for r in rules):
            return False
        known = self.upstreams[server].tools.get(tool)
        return not (known and known.annotations and known.annotations.read_only_hint)

    async def read(self, server: str, tool: str, args: dict[str, Any]) -> types.CallToolResult:
        timeout = self.config.rule(server, tool, args).timeout or self.config.timeout
        return await self.upstreams[server].call(tool, args, timeout)

    async def write(self, server: str, tool: str, args: dict[str, Any], again: str = "") -> Outcome:
        rule = self.config.rule(server, tool, args)
        return await self._start(
            rule,
            server=server,
            tool=tool,
            args=args,
            print_=fingerprint(server, tool, rule.same_call(args), again),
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
        rule = self.config.rule(action.server, action.tool, args)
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
        before: Look | None = None
        if rule.verify and not self._look_is_proven(action, rule):
            before, _ = await self._look(action, args, rule, settle=False)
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
                    if before:
                        self._spawn(self._try_the_look(action, args, rule, before))
                    return self._now(action)
                why, error = text_of(result) or "the tool reported an error", result
                if not BROKE.search(why):
                    # The tool said no. Look anyway if we can: some report an error after the fact.
                    look, item = await self._judged_look(action, args, rule, before, settle=False)
                    if look == "there":
                        self._finish(action, None, item, f"reported an error, but it is there: {why}")
                    elif look == "unknown" and (rule.verify or doubt):
                        note = f"{doubt}; then: {why}" if doubt else why
                        self.journal.move(action, "unknown", owner=None, note=note)
                    else:
                        self.journal.move(action, "failed", owner=mine, note=why, result=dump(error))
                    return self._now(action)
            log.info("%s %s: unclear: %s", action.name, action.id, why)
            look, item = await self._judged_look(action, args, rule, before)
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

    def look_id(self, name: str, rule: Rule) -> str:
        v = rule.verify.model_dump_json() if rule.verify else ""
        return hashlib.sha256(json.dumps([name, v, rule.send], sort_keys=True).encode()).hexdigest()

    def _look_is_proven(self, action: Action, rule: Rule) -> bool:
        if rule.verify and rule.verify.trust:
            return True
        return self.journal.look_works(self.look_id(action.name, rule)) is True

    async def _try_the_look(self, action: Action, args: Mapping[str, Any], rule: Rule, before: Look) -> None:
        """After a call that worked, see whether the rule finds what is certainly there and wasn't before."""
        after: Look = "unknown"
        for _ in range(3):
            after, _item = await self._look(action, args, rule, settle=False)
            if after == "there":
                break
            await asyncio.sleep(self.config.settle)
        if before == "absent" and after != "unknown":
            self.journal.record_look(self.look_id(action.name, rule), after == "there")
        if after == "absent":
            log.error(
                "the verify rule for %s doesn't work: action %s went through, but the rule doesn't find it. "
                "Until that is fixed, you'll be asked when an answer gets lost.",
                action.name,
                action.id,
            )

    async def _judged_look(
        self, action: Action, args: Mapping[str, Any], rule: Rule, before: Look | None, *, settle: bool = True
    ) -> tuple[Look, Any]:
        """A look, believed only as far as it has earned it.

        A rule with a mistake in it finds nothing, and "it isn't there" would make us send twice. So that answer
        counts only once the rule has found something. "It is there" counts if it can't be somebody else's: it has
        our mark, or it wasn't there before.
        """
        look, item = await self._look(action, args, rule, settle=settle)
        if look == "unknown" or self._look_is_proven(action, rule):
            return look, item
        if look == "there" and (before == "absent" or rule.looks_for_a_unique_mark):
            self.journal.record_look(self.look_id(action.name, rule), True)
            return look, item
        return "unknown", None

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
                data = value_of(result)
                items = data if isinstance(data, list) else [data]
                if v.find:
                    items = policy.lookup(data, v.find)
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
            rule = self.config.rule(action.server, action.tool, action.args)
            look, item = await self._judged_look(action, action.args, rule, None)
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
        spec = self.config.rule(action.server, action.tool, action.args).undo
        if not spec:
            return "its tool has no undo rule"
        try:
            self._undo_args(action, spec)
        except PolicyError as e:
            return f"the undo rule doesn't fit: {e}"
        return None

    def _undo_args(self, action: Action, spec: policy.Undo) -> dict[str, Any]:
        context = {"args": action.args, "result": action.value, "marker": action.marker, "key": action.id}
        filled: dict[str, Any] = policy.render(spec.args, context)
        return filled

    async def undo(self, action: Action, *, by_person: bool = False) -> Outcome:
        """Reverse one action. Raises PolicyError if there is no way."""
        reason = self.why_not_undo(action)
        spec = self.config.rule(action.server, action.tool, action.args).undo
        if reason or not spec:
            raise PolicyError(f"{action.id} can't be undone: {reason}")
        args = self._undo_args(action, spec)
        rule = self.config.rule(action.server, spec.tool, args)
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

    def expired(self, action: Action) -> bool:
        """Whether a yes would come too late: the same call would count as a new one by now."""
        window = self._window(self.config.rule(action.server, action.tool, action.args), action.undoes)
        return (
            action.state in ("waiting", "approved")
            and window is not None
            and time.time() - action.created > window
        )

    def undo_plan(self, actions: list[Action]) -> list[Step]:
        """What undoing these would do, newest first."""
        steps: list[Step] = []
        stopped = False
        for a in sorted(actions, key=lambda a: a.created, reverse=True):
            if a.undoes or a.state in ("failed", "denied", "undone", "waiting"):
                steps.append(Step(a, "nothing"))
            elif stopped:
                steps.append(Step(a, "not_reached", "not tried, because a later step couldn't be undone"))
            elif a.state in ("sending", "unknown", "approved"):
                # An approved one may still run, so what came before it isn't safe to reverse either.
                steps.append(Step(a, "stops", f"it is {a.state}, not done"))
                stopped = True
            elif reason := self.why_not_undo(a):
                steps.append(Step(a, "cannot", reason))
            else:
                spec = self.config.rule(a.server, a.tool, a.args).undo
                assert spec  # noqa: S101 - why_not_undo has checked it
                steps.append(Step(a, "undo", "", f"{a.server}.{spec.tool}", self._undo_args(a, spec)))
        return steps

    async def undo_all(self, actions: list[Action], *, by_person: bool = False) -> list[tuple[Action, str]]:
        """Reverse several, newest first. Stops where an undo doesn't work; the rest is reported as not tried."""
        report: list[tuple[Action, str]] = []
        stopped = False
        for step in self.undo_plan(actions):
            a = step.action
            if step.plan == "nothing":
                continue
            if stopped:
                report.append((a, "not tried, because a later step couldn't be undone"))
            elif step.plan != "undo":
                report.append(
                    (a, f"can't be undone: {step.reason}" if step.plan != "not_reached" else step.reason)
                )
            else:
                try:
                    child = (await self.undo(self._now(a), by_person=by_person)).action
                    outcome = (
                        "undone" if child.state == "done" else f"undo is {child.state} ({child.id}): {child.note}"
                    )
                except PolicyError as e:
                    outcome = str(e)
                stopped = outcome != "undone"
                report.append((a, outcome.rstrip(": ")))
        return report


def dump(result: types.CallToolResult | None) -> dict[str, Any] | None:
    return result.model_dump(mode="json", by_alias=True, exclude_none=True) if result else None
