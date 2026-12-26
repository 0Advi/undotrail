"""The dashboard: a page on this computer that shows what happened and lets a person decide."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable
from importlib.resources import files
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import __version__, views
from .engine import Engine
from .journal import Action, Journal
from .policy import Config, PolicyError
from .upstream import NotSent

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}
ASSETS = {
    "app.css": "text/css",
    "app.js": "text/javascript",
    "next.woff2": "font/woff2",
    "mono.woff2": "font/woff2",
}
DECISIONS = ("approve", "deny", "withdraw", "happened", "nothing")


class Refused(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status


class Dashboard:
    def __init__(
        self, config: Config, journal: Journal, token: str, where: str, targets: dict[str, Any] | None
    ) -> None:
        self.config, self.journal, self.token, self.where, self.targets = config, journal, token, where, targets
        self.rules = Engine(config, journal, targets)  # answers questions; it is never started
        self.undoing: dict[str, Any] | None = None
        self.work: asyncio.Task[None] | None = None

    def app(self) -> Starlette:
        api = [
            Route("/api/actions", self.guard(self.actions)),
            Route("/api/actions/{id}", self.guard(self.one)),
            Route("/api/actions/{id}/undo", self.guard(self.undo_one), methods=["POST"]),
            Route("/api/actions/{id}/{verb}", self.guard(self.decide), methods=["POST"]),
            Route("/api/sessions/{run}/undo", self.guard(self.preview)),
            Route("/api/sessions/{run}/undo", self.guard(self.undo_session), methods=["POST"]),
            Route("/api/undo", self.guard(self.progress)),
            Route("/api/tools", self.guard(self.tools)),
        ]
        return Starlette(routes=[Route("/", self.page), Route("/{name}", self.asset), *api])

    # -- the page -----------------------------------------------------------------------------------------

    async def page(self, _: Request) -> Response:
        return Response(self._file("index.html"), media_type="text/html", headers=HEADERS)

    async def asset(self, request: Request) -> Response:
        name = request.path_params["name"]
        if name not in ASSETS:
            return Response(status_code=404)
        return Response(self._file(name), media_type=ASSETS[name], headers=HEADERS)

    @staticmethod
    def _file(name: str) -> bytes:
        return files("undotrail").joinpath("web", name).read_bytes()

    # -- the data -----------------------------------------------------------------------------------------

    def guard(self, handler: Callable[[Request], Awaitable[Any]]) -> Callable[[Request], Awaitable[Response]]:
        async def guarded(request: Request) -> Response:
            given = request.headers.get("x-token", "")
            if not secrets.compare_digest(given.encode(), self.token.encode()):
                return JSONResponse({"error": "This page needs its key."}, 403, headers=HEADERS)
            try:
                return JSONResponse(await handler(request), headers=HEADERS)
            except Refused as e:
                return JSONResponse({"error": str(e)}, e.status, headers=HEADERS)
            except (ValueError, PolicyError, NotSent) as e:
                return JSONResponse({"error": str(e)}, 409, headers=HEADERS)

        return guarded

    def _action(self, request: Request) -> Action:
        action = self.journal.get(request.path_params["id"])
        if not action:
            raise Refused(404, "There is no such action.")
        return action

    async def actions(self, request: Request) -> Any:
        """The latest actions, or only what is new after an event."""
        after = int(request.query_params.get("after", "0"))
        if after:
            seq, rows = self.journal.since(after)
        else:
            seq, _ = self.journal.since(1 << 62)
            rows = self.journal.recent(limit=min(int(request.query_params.get("limit", "300")), 1000))
            seen = {a.id for a in rows}
            # However old: what waits for a person is always there.
            waiting = [*self.journal.recent(state="waiting"), *self.journal.recent(state="unknown")]
            rows += [a for a in waiting if a.id not in seen]
        return {
            "seq": seq,
            "actions": [views.action(self.rules, a) for a in rows],
            "sessions": self.journal.runs(),
            "about": {
                "version": __version__,
                "config": self.where,
                "journal": str(self.journal.path),
                "servers": list(self.config.servers),
            },
        }

    async def one(self, request: Request) -> Any:
        return views.detail(self.rules, self._action(request))

    async def decide(self, request: Request) -> Any:
        action, verb = self._action(request), request.path_params["verb"]
        if verb not in DECISIONS:
            raise Refused(404, "There is no such decision.")
        if verb == "approve" and self.rules.expired(action):
            raise Refused(409, "This is too old to approve. If your agent asks again, you'll be asked again.")
        body = json.loads(await request.body() or b"{}")
        self.journal.decide(action, verb, str(body.get("reason") or "")[:500])
        return views.detail(self.rules, self._action(request))

    async def undo_one(self, request: Request) -> Any:
        action = self._action(request)
        if self.undoing and self.undoing["running"]:
            raise Refused(409, "Another undo is still running.")
        async with Engine(self.config, self.journal, self.targets) as engine:
            child = (await engine.undo(action, by_person=True)).action
        if child.state != "done":
            raise Refused(409, f"The undo is {child.state}: {child.note}")
        return views.detail(self.rules, self._action(request))

    async def preview(self, request: Request) -> Any:
        return views.plan(self.rules, request.path_params["run"])

    async def undo_session(self, request: Request) -> Any:
        """Run the plan that the person saw. If anything has changed since, run nothing."""
        run = request.path_params["run"]
        if self.undoing and self.undoing["running"]:
            raise Refused(409, "Another undo is still running.")
        body = json.loads(await request.body() or b"{}")
        now = views.plan(self.rules, run)
        if body.get("plan") != now["plan"]:
            raise Refused(412, "This session changed after you opened the preview. Nothing was undone.")
        total = sum(s["plan"] == "undo" for s in now["steps"])
        self.undoing = {"run": run, "running": True, "total": total, "report": [], "error": None}
        self.work = asyncio.create_task(self._undo_session(run, self.undoing))
        return self.undoing

    async def _undo_session(self, run: str, status: dict[str, Any]) -> None:
        try:
            async with Engine(self.config, self.journal, self.targets) as engine:
                report = await engine.undo_all(self.journal.recent(run=run, limit=10_000), by_person=True)
                # Closing the connections can take a while, and nobody needs to wait for that.
                status["report"] = [{"id": a.id, "outcome": outcome} for a, outcome in report]
                status["running"] = False
        except Exception as e:
            status["error"] = str(e) or type(e).__name__
        finally:
            status["running"] = False

    async def progress(self, _: Request) -> Any:
        return self.undoing or {"running": False}

    async def tools(self, _: Request) -> Any:
        """How each tool is protected. Asks the servers, which can take a moment."""

        async def ask(name: str) -> dict[str, Any]:
            try:
                await self.rules.upstreams[name].refresh()
            except NotSent as e:
                return {"server": name, "error": str(e), "tools": []}
            return {"server": name, "error": None, "tools": views.protection(self.rules, name)}

        return {"servers": await asyncio.gather(*(ask(n) for n in self.rules.upstreams)), "config": self.where}


def app(
    config: Config,
    journal: Journal,
    token: str,
    targets: dict[str, Any] | None = None,
    where: str = "undotrail.yaml",
) -> Starlette:
    return Dashboard(config, journal, token, where, targets).app()
