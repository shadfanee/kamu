"""MCP servers as tool providers (Streamable HTTP over TCP or a Unix socket, or stdio).

Each operation opens its own MCP session. That costs a handshake per call
(milliseconds on loopback) but means a server restart, a dropped connection or
a hung call never leaves the gateway with a broken long-lived session.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx2
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from kamu.config.schema import McpServer
from kamu.config.secrets import Secret
from kamu.tools.base import ToolResult, ToolSpec

log = logging.getLogger("kamu.mcp")


class McpProvider:
    def __init__(self, cfg: McpServer, token: Secret | None = None) -> None:
        self.cfg = cfg
        self.name = cfg.name
        self.untrusted = cfg.untrusted
        # Overrides gateway.tool_timeout for this server's calls (None: use it).
        self.call_timeout = cfg.call_timeout
        self._token = token

    def _client(self) -> tuple[Client, AbstractAsyncContextManager[Any] | None]:
        if self.cfg.transport == "stdio":
            cmd = self.cfg.command
            return Client(StdioServerParameters(command=cmd[0], args=list(cmd[1:]))), None
        assert self.cfg.url is not None
        headers = {"Authorization": f"Bearer {self._token.reveal()}"} if self._token else {}
        transport = httpx2.AsyncHTTPTransport(uds=self.cfg.uds, trust_env=False) if self.cfg.uds else None
        hc = httpx2.AsyncClient(
            headers=headers, timeout=httpx2.Timeout(self.cfg.timeout), trust_env=False, transport=transport
        )
        return Client(streamable_http_client(self.cfg.url, http_client=hc)), hc

    async def list_tools(self) -> list[ToolSpec]:
        async with asyncio.timeout(self.cfg.timeout):
            client, hc = self._client()
            try:
                async with client as c:
                    result = await c.list_tools()
            finally:
                if hc is not None:
                    await hc.__aexit__(None, None, None)
        specs = []
        for t in result.tools:
            schema = t.input_schema if isinstance(getattr(t, "input_schema", None), dict) else {}
            specs.append(
                ToolSpec(
                    server=self.name,
                    name=t.name,
                    description=t.description or "",
                    parameters=schema,
                    untrusted=self.untrusted,
                    kind="mcp",
                )
            )
        return specs

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float) -> ToolResult:
        try:
            async with asyncio.timeout(timeout):
                client, hc = self._client()
                try:
                    async with client as c:
                        r = await c.call_tool(tool, arguments)
                finally:
                    if hc is not None:
                        await hc.__aexit__(None, None, None)
        except TimeoutError:
            return ToolResult(False, f"tool timed out after {timeout:g}s", error_code="timeout")
        except asyncio.CancelledError:
            raise
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                # anyio may wrap our cancellation in an exception group (Python 3.12).
                raise asyncio.CancelledError from e
            log.warning("mcp %s: call to %s failed: %s", self.name, tool, type(e).__name__)
            return ToolResult(False, "the tool's server could not be reached or failed", error_code="unavailable")
        parts = []
        for item in r.content or []:
            text = getattr(item, "text", None)
            if isinstance(text, str):
                parts.append(text)
            else:
                parts.append(f"[{getattr(item, 'type', 'content')} omitted]")
        text = "\n".join(parts)
        structured = r.structured_content
        if not text and structured is not None:
            text = json.dumps(structured, ensure_ascii=False)
        if r.is_error:
            return ToolResult(False, text or "tool error", structured, error_code="tool_error")
        return ToolResult(True, text, structured)
