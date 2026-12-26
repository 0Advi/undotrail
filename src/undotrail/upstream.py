"""A connection to one MCP server, reopened when it drops. It never sends a call again by itself."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import mcp_types as types
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.exceptions import MCPError

from .policy import Server

CONNECT_TIMEOUT = 60
REFUSED = {types.PARSE_ERROR, types.INVALID_REQUEST, types.METHOD_NOT_FOUND, types.INVALID_PARAMS}
# A tool error that reads like this says that something broke on the way, not that the request was wrong.
# "Error executing tool x" with no reason is what the MCP SDK answers when a tool crashed, at whatever point.
BROKE = re.compile(
    r"^\s*error executing tool \S+\s*$|"
    r"time[d]?[ -]?out|\b50[0234]\b|connection|network|socket|broken pipe|unavailable|bad gateway|"
    r"internal (server )?error|\beof\b|reset by peer|try again",
    re.IGNORECASE,
)


class NotSent(Exception):
    """The call certainly had no effect: it never left, or the server refused it before running it."""


class Unclear(Exception):
    """The call may or may not have had an effect."""


def text_of(result: types.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))


class Upstream:
    def __init__(self, name: str, target: Server | Any) -> None:
        self.name = name
        self.target = target
        self.tools: dict[str, types.Tool] = {}
        self._client: Client | None = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[Client]:
        t = self.target
        if not isinstance(t, Server):  # an in-process server, for tests
            async with Client(t, cache=None, validate_tool_results=False) as client:
                yield client
        elif t.command:
            params = StdioServerParameters(command=t.command, args=t.args, env=t.env, cwd=t.cwd)
            async with Client(params, cache=None, validate_tool_results=False) as client:
                yield client
        else:
            async with create_mcp_http_client(headers=t.headers) as http:
                transport: AbstractAsyncContextManager[Any] = streamable_http_client(
                    t.url or "", http_client=http, keep_open_on_network_error=True
                )
                async with Client(transport, cache=None, validate_tool_results=False) as client:
                    yield client

    async def _hold(self, ready: asyncio.Future[Client], stop: asyncio.Event) -> None:
        # A connection must be closed by the task that opened it, so each one lives in a task of its own.
        try:
            async with self._open() as client:
                if not ready.done():
                    ready.set_result(client)
                await stop.wait()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not ready.done():
                ready.set_exception(NotSent(f"can't connect to {self.name}: {_reason(e)}"))
        finally:
            if not ready.done():
                ready.cancel()

    async def client(self) -> Client:
        async with self._lock:
            if self._client and self._task and not self._task.done():
                return self._client
            self._client = None
            ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._hold(ready, self._stop))
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    client = await ready
                    await self._list(client)
            except TimeoutError:
                self._task.cancel()
                raise NotSent(f"{self.name} didn't answer within {CONNECT_TIMEOUT} seconds") from None
            except MCPError as e:
                self._stop.set()
                raise NotSent(f"can't list the tools of {self.name}: {e}") from None
            self._client = client
            return client

    def drop(self) -> None:
        """Let go of this connection. The next call opens a new one."""
        self._stop.set()
        self._client = None

    async def close(self) -> None:
        self.drop()
        if self._task:
            _, late = await asyncio.wait([self._task], timeout=5)
            for task in late:
                task.cancel()

    async def _list(self, client: Client) -> None:
        tools: dict[str, types.Tool] = {}
        cursor = None
        while True:
            page = await client.session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
            tools.update((t.name, t) for t in page.tools)
            cursor = page.next_cursor
            if not cursor:
                break
        self.tools = tools

    async def refresh(self) -> dict[str, types.Tool]:
        fresh = self._client is None
        client = await self.client()
        if not fresh:
            try:
                await self._list(client)
            except MCPError:
                self.drop()
                await self.client()
        return self.tools

    async def call(self, tool: str, args: dict[str, Any], timeout: float) -> types.CallToolResult:
        """Send a call once. Raises NotSent or Unclear if there is no answer from the tool."""
        client = await self.client()
        try:
            async with asyncio.timeout(timeout + 5):
                result = await client.session.call_tool(tool, args, read_timeout_seconds=timeout)
        except MCPError as e:
            if e.code in REFUSED:
                raise NotSent(f"{self.name} refused the call: {e}") from None
            if e.code == types.CONNECTION_CLOSED:
                self.drop()
            raise Unclear(str(e) or type(e).__name__) from None
        except Exception as e:
            self.drop()
            raise Unclear(_reason(e)) from None
        return result


def _reason(e: BaseException) -> str:
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return str(e) or type(e).__name__
