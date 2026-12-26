"""The dashboard: a page on this computer that lists actions and lets a person decide about them."""

from __future__ import annotations

import asyncio
import secrets
from importlib.resources import files
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .engine import Engine
from .journal import Action, Journal
from .policy import Config, PolicyError
from .server import brief

SECURITY = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def app(config: Config, journal: Journal, token: str, targets: dict[str, Any] | None = None) -> Starlette:
    probe = Engine(config, journal, targets)  # only for its rules; it is never started
    undoing = asyncio.Lock()

    def row(a: Action) -> dict[str, Any]:
        return brief(a) | {
            "run": a.run,
            "attempts": a.attempts,
            "created": a.created,
            "can_undo": probe.why_not_undo(a) is None,
            "events": journal.events(a.id),
        }

    def allowed(request: Request) -> bool:
        return secrets.compare_digest(request.headers.get("x-token", "").encode(), token.encode())

    async def page(_: Request) -> Response:
        return HTMLResponse(files("undotrail").joinpath("ui.html").read_text("utf-8"), headers=SECURITY)

    async def actions(request: Request) -> Response:
        if not allowed(request):
            return JSONResponse({"error": "open the address that `undotrail ui` printed"}, 403)
        return JSONResponse([row(a) for a in journal.recent(limit=200)], headers=SECURITY)

    async def decide(request: Request) -> Response:
        if not allowed(request):
            return JSONResponse({"error": "open the address that `undotrail ui` printed"}, 403)
        action, verb = journal.get(request.path_params["id"]), request.path_params["verb"]
        if not action:
            return JSONResponse({"error": "no such action"}, 404)
        try:
            if verb == "undo":
                async with undoing, Engine(config, journal, targets) as engine:
                    done = (await engine.undo(action, by_person=True)).action
                if done.state != "done":
                    return JSONResponse({"error": f"The undo is {done.state}: {done.note}"}, 409)
            elif verb in ("approve", "deny", "happened", "nothing"):
                journal.decide(action, verb)
            else:
                return JSONResponse({"error": "no such decision"}, 404)
        except (ValueError, PolicyError) as e:
            return JSONResponse({"error": str(e)}, 409)
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/", page),
            Route("/api/actions", actions),
            Route("/api/actions/{id}/{verb}", decide, methods=["POST"]),
        ]
    )
