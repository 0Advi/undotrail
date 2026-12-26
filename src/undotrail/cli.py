"""The `undotrail` command."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import yaml

from . import __version__
from .engine import Engine
from .journal import Action, Journal
from .policy import Config, PolicyError, Rule, load
from .server import Gateway
from .upstream import NotSent

STARTER = """\
# undotrail stands between your agent and these MCP servers.
# Values like ${GITHUB_TOKEN} come from the environment.
servers:
  bank:
    command: PYTHON
    args: [-m, undotrail.demo.bank]
    env: {BANK_DB: /tmp/undotrail-bank.db}
"""
RULES = """\

# Without a rule, a tool that changes something is written down and never runs twice by accident.
# A rule adds more. Every part is optional:
#
# tools:
#   bank.refund:
#     send: {note: "{{marker}}"}          # put a unique mark into a text field ...
#     verify:                              # ... and look for it when the answer got lost
#       tool: list_refunds
#       args: {charge: "{{args.charge}}"}
#       find: refunds
#       match: {note: {contains: "{{marker}}"}}
#     undo: {tool: cancel_refund, args: {id: "{{result.id}}"}}
#     approve: {amount: {gt: 1000}}        # ask a person above 1000 (or: approve: true)
"""


def main(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="undotrail", description="No double actions, a record, and undo, for AI agents."
    )
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument(
        "-c",
        "--config",
        type=Path,
        default=Path(os.environ.get("UNDOTRAIL_CONFIG", "undotrail.yaml")),
        help="the config file (default: $UNDOTRAIL_CONFIG or ./undotrail.yaml)",
    )
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    sub.add_parser("demo", help="see the problem and the fix in ten seconds; needs no setup")
    s = sub.add_parser("init", help="make a config file")
    s.add_argument("--from", dest="source", type=Path, help="take over the servers of an .mcp.json file")
    sub.add_parser("check", help="connect to the servers and show how well each tool is protected")
    sub.add_parser("run", help="be the MCP server that your agent talks to (over stdin and stdout)")
    s = sub.add_parser("log", help="list the latest actions")
    s.add_argument("--run", help="only this session")
    s.add_argument("--state", help="only this state, such as waiting or unknown")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("show", help="show one action and its history")
    s.add_argument("id")
    for verb, text in (("approve", "let a waiting action go ahead"), ("deny", "say no to a waiting action")):
        s = sub.add_parser(verb, help=text)
        s.add_argument("id")
    s = sub.add_parser("resolve", help="say what became of an unknown action, after you have checked")
    s.add_argument("id")
    s.add_argument("what", choices=["happened", "nothing"])
    s = sub.add_parser("undo", help="reverse one action, or everything in a session")
    s.add_argument("id", nargs="?")
    s.add_argument("--run", help="undo this whole session, newest first")
    s.add_argument("--yes", action="store_true", help="don't ask")
    s = sub.add_parser("ui", help="open the dashboard on this computer")
    s.add_argument("--port", type=int, default=7333)
    s.add_argument("--no-open", action="store_true", help="only print the address")
    args = p.parse_args(argv)
    # Stdout belongs to the MCP connection, so everything else goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="undotrail: %(message)s")
    try:
        sys.exit(run(args))
    except (PolicyError, NotSent, ValueError) as e:
        sys.exit(f"undotrail: {e}")
    except (sqlite3.Error, OSError) as e:
        sys.exit(f"undotrail: can't use the journal or a file: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


def run(args: argparse.Namespace) -> int:
    if args.cmd == "demo":
        from .demo.run import main as demo

        asyncio.run(demo())
        return 0
    if args.cmd == "init":
        return init(args.config, args.source)
    config = load(args.config)
    if args.cmd == "check":
        return asyncio.run(check(config))
    journal = Journal(config.journal_path)
    try:
        return with_journal(args, config, journal)
    finally:
        journal.close()


def with_journal(args: argparse.Namespace, config: Config, journal: Journal) -> int:
    match args.cmd:
        case "run":
            asyncio.run(serve(config, journal))
        case "log":
            actions = journal.recent(run=args.run, state=args.state, limit=args.n)
            if args.json:
                print(json.dumps([vars(a) for a in actions], indent=1, ensure_ascii=False))
            else:
                for a in actions:
                    print(line(a))
                if not actions:
                    print("nothing yet")
        case "show":
            a = one(journal, args.id)
            print(line(a))
            print("args:  ", json.dumps(a.args, ensure_ascii=False))
            if a.value is not None:
                print("result:", json.dumps(a.value, ensure_ascii=False))
            for e in journal.events(a.id):
                print(f"  {clock(e['at'])}  {e['state']:<9} {e['note']}")
        case "approve" | "deny":
            a = one(journal, args.id)
            print(f"{a.id} is {journal.decide(a, args.cmd)}")
            if args.cmd == "approve":
                print("It runs when the agent makes the same call again.")
        case "resolve":
            a = one(journal, args.id)
            print(f"{a.id} is {journal.decide(a, args.what)}")
        case "undo":
            return undo(args, config, journal)
        case "ui":
            ui(args, config, journal)
    return 0


def clock(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def line(a: Action) -> str:
    text = json.dumps(a.args, ensure_ascii=False)
    text = text if len(text) <= 80 else text[:77] + "..."
    undo_of = f"  (undo of {a.undoes})" if a.undoes else ""
    note = f"\n    {a.note}" if a.note else ""
    return f"{a.id}  {clock(a.created)}  run {a.run}  {a.state:<8} {a.name} {text}{undo_of}{note}"


def one(journal: Journal, prefix: str) -> Action:
    found = journal.find(prefix)
    if len(found) != 1:
        raise ValueError(f"{'several actions start' if found else 'no action starts'} with {prefix!r}")
    return found[0]


def init(path: Path, source: Path | None) -> int:
    if path.exists():
        raise ValueError(f"{path} exists already")
    text = STARTER.replace("PYTHON", json.dumps(sys.executable))
    if source:
        try:
            servers = json.loads(source.read_text())["mcpServers"]
            keep = ("command", "args", "env", "cwd", "url", "headers")
            taken = {n: {k: s[k] for k in keep if s.get(k)} for n, s in servers.items() if "undotrail" not in n}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise ValueError(f"can't read mcpServers from {source}: {e}") from None
        text = yaml.safe_dump({"servers": taken}, sort_keys=False)
        Config.model_validate({"servers": taken})
    # The file may hold keys that came with the servers, so only the owner may read it.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text + RULES)
    print(f"Made {path}. Next: undotrail check")
    return 0


def protection(rule: Rule) -> str:
    parts = ["never twice"]
    if rule.verify:
        parts.append("checks lost answers")
    elif rule.safe_to_resend:
        parts.append("safe to resend")
    else:
        parts.append("a lost answer needs you")
    if rule.undo:
        parts.append("can be undone")
    if rule.approve:
        parts.append("asks you" if rule.approve is True else "sometimes asks you")
    return ", ".join(parts)


async def check(config: Config) -> int:
    """Show each tool's protection, and find rules that point at tools that don't exist."""
    problems: list[str] = []
    journal = Journal(":memory:")
    engine = Engine(config, journal)
    for name, upstream in engine.upstreams.items():
        try:
            tools = await upstream.refresh()
        except NotSent as e:
            problems.append(str(e))
            continue
        print(f"{name}")
        for tool in sorted(tools):
            rules = [r for r in config.rules(name, tool) if r.kind != "read"] or [Rule()]
            if not engine.is_write(name, tool):
                print(f"  {tool:<32} reads")
                continue
            for rule in rules:
                case = f"{tool} ({', '.join(f'{k}: {v}' for k, v in rule.when.items())})" if rule.when else tool
                print(f"  {case:<32} changes things: {protection(rule)}")
        for full, found in config.tools.items():
            server, _, tool = full.partition(".")
            if server != name:
                continue
            exact = not set(full) & set("*?[")
            needed = [tool] if exact else []
            rules = found if isinstance(found, list) else [found]
            needed += [x.tool for rule in rules for x in (rule.verify, rule.undo) if x]
            problems += [
                f"the rule for {full} needs {t}, which {name} doesn't have" for t in needed if t not in tools
            ]
    await asyncio.gather(*(u.close() for u in engine.upstreams.values()))
    for problem in problems:
        print(f"PROBLEM: {problem}")
    return 1 if problems else 0


async def serve(config: Config, journal: Journal) -> None:
    async with Engine(config, journal) as engine:
        await Gateway(engine).serve_stdio()


def undo(args: argparse.Namespace, config: Config, journal: Journal) -> int:
    if bool(args.id) == bool(args.run):
        raise ValueError("pass the id of an action, or --run with a session")
    actions = [one(journal, args.id)] if args.id else journal.recent(run=args.run, limit=10000)
    if args.id:
        reason = Engine(config, journal).why_not_undo(actions[0])
        if reason:
            raise ValueError(f"{actions[0].id} can't be undone: {reason}")
    todo = [a for a in actions if a.state == "done" and not a.undoes]
    if not todo:
        print("There is nothing to undo.")
        return 0
    for a in todo:
        print(line(a))
    if not args.yes and input(f"Undo {len(todo)} of these? [y/N] ").strip().lower() != "y":
        return 1

    async def work() -> int:
        async with Engine(config, journal) as engine:
            report = await engine.undo_all(actions, by_person=True)
        for a, outcome in report:
            print(f"{a.id}  {a.name}: {outcome}")
        return 0 if all(outcome == "undone" for _, outcome in report) else 1

    return asyncio.run(work())


def ui(args: argparse.Namespace, config: Config, journal: Journal) -> None:
    import webbrowser

    import uvicorn

    from .ui import app

    token = secrets.token_urlsafe(24)
    # After the #, so that the token is never sent as part of an address or kept in a log.
    address = f"http://127.0.0.1:{args.port}/#{token}"
    print(f"Dashboard: {address}", flush=True)
    if not args.no_open:
        webbrowser.open(address)
    uvicorn.run(
        app(config, journal, token, where=str(args.config.resolve())),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )
