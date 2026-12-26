"""What the dashboard shows, as plain data."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from . import policy
from .engine import Engine, Step
from .journal import Action
from .policy import Rule

HIDDEN = "[hidden]"
WORDS = {
    "gt": "is over {}",
    "gte": "is {} or more",
    "lt": "is under {}",
    "lte": "is {} or less",
    "contains": "contains {}",
    "in": "is one of {}",
    "not": "isn't {}",
}


def _say(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(map(_say, value))
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def condition(path: str, want: Any) -> str:
    if isinstance(want, dict) and want and set(want) <= WORDS.keys():
        return f"{path} " + " and ".join(WORDS[op].format(_say(x)) for op, x in want.items())
    return f"{path} is {_say(want)}"


def why_asked(rule: Rule, args: Mapping[str, Any]) -> list[dict[str, str]]:
    """The conditions that made us ask a person about this call."""
    if not isinstance(rule.approve, dict):
        return []
    out = []
    for path, want in rule.approve.items():
        verdict = policy.judge(policy.lookup(args, path), want)
        if verdict is None:
            out.append({"arg": path, "text": f"{path} can't be compared with your rule"})
        elif verdict:
            out.append({"arg": path, "text": condition(path, want)})
    return out


def action(engine: Engine, a: Action) -> dict[str, Any]:
    """One row."""
    rule = engine.config.rule(a.server, a.tool, a.args)
    reason = engine.why_not_undo(a) if a.state == "done" and not a.undoes else None
    undone_by = engine.journal.undo_of(a.id)
    return {
        "id": a.id,
        "run": a.run,
        "tool": a.name,
        "args": a.args,
        "state": a.state,
        "note": a.note,
        "tries": a.attempts,
        "asked": a.asked,
        "created": a.created,
        "updated": a.updated,
        "undoes": a.undoes,
        "undo": {"possible": a.state == "done" and not a.undoes and reason is None, "reason": reason},
        "undone_by": undone_by and {"id": undone_by.id, "state": undone_by.state, "note": undone_by.note},
        "hidden": [k for k, v in a.args.items() if v == HIDDEN and k in rule.redact],
        "first": [*(rule.approve if isinstance(rule.approve, dict) else ()), *(rule.identity or ())],
        "expired": engine.expired(a),
    }


def detail(engine: Engine, a: Action) -> dict[str, Any]:
    """Everything about one action."""
    rule = engine.config.rule(a.server, a.tool, a.args)
    step = engine.undo_plan([a])[0]
    return action(engine, a) | {
        "result": a.value,
        "events": engine.journal.events(a.id),
        "why_asked": why_asked(rule, a.args),
        "asks_always": rule.approve is True,
        "window": engine.config.window if rule.window is None else rule.window,
        "approval_wait": engine.config.approval_wait,
        "looks_with": rule.verify.tool if rule.verify else None,
        "marker": a.marker if "marker" in policy.placeholders(rule.send) else None,
        "undo_call": {"tool": step.tool, "args": step.args} if step.plan == "undo" else None,
    }


def plan(engine: Engine, run: str) -> dict[str, Any]:
    """What undoing a session would do. `plan` is a mark of exactly this, so that nothing else gets run."""
    steps = engine.undo_plan(engine.journal.recent(run=run, limit=10_000))
    rows = [_step(engine, s) for s in steps]
    raw = json.dumps(
        [[r["id"], r["state"], r["plan"], r["undo_tool"], r["undo_args"]] for r in rows], sort_keys=True
    )
    return {"run": run, "steps": rows, "plan": hashlib.sha256(raw.encode()).hexdigest()}


def _step(engine: Engine, s: Step) -> dict[str, Any]:
    asks = False
    if s.plan == "undo":
        server, _, tool = s.tool.partition(".")
        asks = engine.config.rule(server, tool, s.args).needs_approval(s.args)
    return {
        "id": s.action.id,
        "tool": s.action.name,
        "args": s.action.args,
        "state": s.action.state,
        "created": s.action.created,
        "undoes": s.action.undoes,
        "plan": s.plan,
        "reason": s.reason,
        "undo_tool": s.tool,
        "undo_args": s.args,
        "asks": asks,
    }


def protection(engine: Engine, server: str) -> list[dict[str, Any]]:
    """How well each tool of a server is protected, the least protected first."""
    out: list[dict[str, Any]] = []
    for tool in sorted(engine.upstreams[server].tools):
        if not engine.is_write(server, tool):
            out.append({"tool": f"{server}.{tool}", "writes": False})
            continue
        for rule in [r for r in engine.config.rules(server, tool) if r.kind != "read"] or [Rule()]:
            look = rule.verify.tool if rule.verify else None
            works = engine.journal.look_works(engine.look_id(f"{server}.{tool}", rule)) if rule.verify else None
            if rule.verify and rule.verify.trust:
                works = True
            asks = [condition(p, w) for p, w in rule.approve.items()] if isinstance(rule.approve, dict) else []
            out.append(
                {
                    "tool": f"{server}.{tool}",
                    "writes": True,
                    "when": [condition(p, w) for p, w in rule.when.items()],
                    "window": engine.config.window if rule.window is None else rule.window,
                    "looks_with": look,
                    "look_works": works,
                    "resend": rule.safe_to_resend,
                    "undo": rule.undo.tool if rule.undo else None,
                    "asks": "always" if rule.approve is True else asks,
                }
            )
    return sorted(
        out, key=lambda t: (not t["writes"], bool(t.get("looks_with") or t.get("resend")), bool(t.get("undo")))
    )
