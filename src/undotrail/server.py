"""The gateway as an MCP server: shows the tools of the servers behind it, and passes writes to the engine."""

from __future__ import annotations

import copy
import json
import logging
import os
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .engine import Engine, Outcome
from .journal import Action
from .policy import PolicyError
from .upstream import NotSent, Unclear

log = logging.getLogger("undotrail")
AGAIN = "_again"
AGAIN_HELP = (
    "Leave this out. An identical call returns the earlier result and doesn't run twice. "
    "Only to do the same thing a second time on purpose, say here why."
)
INSTRUCTIONS = (
    "These tools go through undotrail. If a call fails or times out, make the same call again with the same "
    "arguments: it won't happen twice. undotrail_history lists what was done, and undotrail_undo reverses it."
)
HISTORY = types.Tool(
    name="undotrail_history",
    description="List the actions that changed something, newest first, with their ids and states.",
    input_schema={
        "type": "object",
        "properties": {
            "all_runs": {"type": "boolean", "description": "Also list actions of earlier sessions."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        },
    },
    annotations=types.ToolAnnotations(read_only_hint=True),
)
UNDO = types.Tool(
    name="undotrail_undo",
    description=(
        "Reverse one action by its id, or with whole_run everything that this session did, newest first. "
        "Says for each action whether it was undone."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action_id": {"type": "string", "description": "An id from undotrail_history."},
            "whole_run": {"type": "boolean"},
        },
    },
    annotations=types.ToolAnnotations(destructive_hint=True),
)


def say(text: str, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=error)


def brief(a: Action) -> dict[str, Any]:
    out = {"id": a.id, "tool": a.name, "args": a.args, "state": a.state, "note": a.note, "undoes": a.undoes}
    return {k: v for k, v in out.items() if v}


def answer(outcome: Outcome) -> types.CallToolResult:
    """What the agent gets to read."""
    a = outcome.action
    saved = types.CallToolResult.model_validate(a.result) if a.result else None
    if a.state == "done":
        result = saved or say(f"This was done (action {a.id}); there is no saved answer.")
        if outcome.repeat:
            note = (
                f"[undotrail] This is the saved answer of action {a.id}, which did exactly this already. "
                f"It didn't run again. To do it a second time on purpose, pass {AGAIN} with the reason."
            )
            result.content = [*result.content, types.TextContent(type="text", text=note)]
        return result
    if a.state == "waiting":
        return say(
            f"[undotrail] Not done yet: a person has to approve this (action {a.id}), in the undotrail dashboard "
            f"or with `undotrail approve {a.id}`. Tell the user. After that, make the same call again.",
            error=True,
        )
    if a.state == "denied":
        return say(f"[undotrail] Not done. {a.note.capitalize()} (action {a.id}). Don't try again.", error=True)
    if a.state == "failed":
        note = f"[undotrail] This had no effect (action {a.id}): {a.note}. It is safe to call again."
        if saved:
            saved.content = [*saved.content, types.TextContent(type="text", text=note)]
            saved.is_error = True
            return saved
        return say(note, error=True)
    if a.state == "unknown":
        return say(
            f"[undotrail] It is unclear whether this happened (action {a.id}): {a.note}. Don't try another way. "
            f"Tell the user: they should check, and then run `undotrail resolve {a.id} happened` or "
            f"`undotrail resolve {a.id} nothing`.",
            error=True,
        )
    return say(
        f"[undotrail] This is still running (action {a.id}). Make the same call again to wait for it.", True
    )


class Gateway:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._met = False
        self.server: Server[Any] = Server(
            "undotrail",
            version=__version__,
            instructions=INSTRUCTIONS,
            on_list_tools=self.list_tools,
            on_call_tool=self.call_tool,
        )

    def public(self, server: str, tool: str) -> str:
        """One server keeps its tool names. With several, the server's name goes in front."""
        return tool if len(self.engine.upstreams) == 1 else f"{server}__{tool}"

    def private(self, name: str) -> tuple[str, str]:
        if len(self.engine.upstreams) == 1:
            return next(iter(self.engine.upstreams)), name
        server, _, tool = name.partition("__")
        return server, tool

    def _meet(self, ctx: Any) -> None:
        """Remember who is asking, for the record."""
        if self._met:
            return
        self._met = True
        params = getattr(getattr(ctx, "session", None), "client_params", None)
        name = params.client_info.name if params else ""
        self.engine.journal.open_run(self.engine.run, self.engine.owner, name, os.getcwd())

    async def list_tools(self, _ctx: Any, _params: Any) -> types.ListToolsResult:
        tools = []
        for name, upstream in self.engine.upstreams.items():
            try:
                known = await upstream.refresh()
            except NotSent as e:  # one server that is down doesn't take the others with it
                log.error("%s", e)
                continue
            for tool in known.values():
                shown = tool.model_copy(update={"name": self.public(name, tool.name)})
                if self.engine.is_write(name, tool.name):
                    schema = copy.deepcopy(tool.input_schema)
                    schema.setdefault("type", "object")
                    properties = schema.setdefault("properties", {})
                    rules = self.engine.config.rules(name, tool.name)
                    for filled in set.intersection(*(r.filled for r in rules)) if rules else ():
                        properties.pop(filled, None)
                        if filled in schema.get("required", []):
                            schema["required"].remove(filled)
                    properties[AGAIN] = {"type": "string", "description": AGAIN_HELP}
                    # An answer that was found by looking needn't have the promised shape.
                    shown = shown.model_copy(update={"input_schema": schema, "output_schema": None})
                tools.append(shown)
        return types.ListToolsResult(tools=[*tools, HISTORY, UNDO])

    async def call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        self._meet(ctx)
        args = dict(params.arguments or {})
        if params.name == HISTORY.name:
            limit = args.get("limit", 50)
            if not isinstance(limit, int) or isinstance(limit, bool):
                return say("[undotrail] limit must be a whole number.", error=True)
            run = None if args.get("all_runs") is True else self.engine.run
            actions = self.engine.journal.recent(run=run, limit=max(1, min(limit, 200)))
            return say(json.dumps([brief(a) for a in actions], ensure_ascii=False))
        if params.name == UNDO.name:
            return await self.undo(args)
        server, tool = self.private(params.name)
        if server not in self.engine.upstreams:
            return say(f"[undotrail] There is no tool {params.name}.", error=True)
        again = str(args.pop(AGAIN, "") or "")
        try:
            if not self.engine.upstreams[server].tools:
                await self.engine.upstreams[server].refresh()
            if self.engine.is_write(server, tool, args):
                return answer(await self.engine.write(server, tool, args, again))
            return await self.engine.read(server, tool, args)
        except (NotSent, Unclear) as e:
            return say(f"[undotrail] {e}", error=True)

    async def undo(self, args: dict[str, Any]) -> types.CallToolResult:
        journal = self.engine.journal
        if args.get("whole_run") is True:
            actions = journal.recent(run=self.engine.run, limit=1000)
        elif args.get("action_id"):
            actions = journal.find(str(args["action_id"]))
            if len(actions) != 1:
                return say(f"[undotrail] There is no single action {args['action_id']}.", error=True)
            reason = self.engine.why_not_undo(actions[0])
            if reason:
                return say(f"[undotrail] {actions[0].id} can't be undone: {reason}.", error=True)
        else:
            return say("[undotrail] Pass action_id or whole_run.", error=True)
        try:
            report = await self.engine.undo_all(actions)
        except PolicyError as e:
            return say(f"[undotrail] {e}", error=True)
        lines = [{"id": a.id, "tool": a.name, "outcome": outcome} for a, outcome in report]
        return say(
            json.dumps(lines, ensure_ascii=False) if lines else "There was nothing to undo.",
            error=any(outcome != "undone" for _, outcome in report),
        )

    async def serve_stdio(self) -> None:
        async with stdio_server() as (read, write):
            await self.server.run(read, write, self.server.create_initialization_options())
