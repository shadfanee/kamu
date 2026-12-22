"""In-process test harness: fake model + fake MCP server + gateway on temp sockets."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kamu.cli.client import KamuClient
from kamu.config.policy import Policy
from kamu.config.schema import KamuConfig
from kamu.fakes.fake_mcp import FakeMcpState, build_http_app
from kamu.fakes.fake_model import FakeModel, Lifecycle
from kamu.fakes.serve import serve
from kamu.gateway.app import RuntimePaths, build_gateway, run
from kamu.gateway.core import Gateway

from .helpers.keys import TestDevice, write_registry

TOKEN = "test-token-123"
MEMORY_KEY = "11" * 32  # hex; used only when a test sets memory.key_credential

POLICY: dict[str, Any] = {
    "version": 1,
    "tools": {
        "mail.list_accounts": {"tier": "read"},
        "mail.recent_messages": {"tier": "read"},
        "mail.slow": {"tier": "read"},
        "mail.fail": {"tier": "read"},
        "mail.set_flag": {"tier": "act"},
        "mail.send_message": {"tier": "never"},
        "kamu.draft_reply": {"tier": "draft"},
    },
}


@dataclass
class H:
    gw: Gateway
    fm: FakeModel
    mcp: FakeMcpState
    rt: RuntimePaths
    phone: TestDevice
    dir: Path
    clients: list[KamuClient] = field(default_factory=list)

    async def connect(self, kind: str = "cli") -> KamuClient:
        path = self.rt.cli_socket if kind == "cli" else self.rt.main_socket
        assert path
        c = await KamuClient.connect(path)
        first = await c.recv()
        assert first is not None and first["type"] == "status"
        self.clients.append(c)
        return c


async def ask(
    c: KamuClient, text: str, conversation: str = "c1", message: str = "m1", timeout: float = 20
) -> list[dict[str, Any]]:
    """Send a user message; collect everything up to message_done/error for it."""
    await c.send(
        {
            "type": "user_message",
            "conversation_id": conversation,
            "message_id": message,
            "device_id": "test",
            "text": text,
        }
    )
    out = []
    async with asyncio.timeout(timeout):
        while True:
            msg = await c.recv()
            assert msg is not None, "connection closed"
            out.append(msg)
            if msg.get("message_id") == message and msg["type"] in ("message_done", "error"):
                return out


def text_of(events: list[dict[str, Any]]) -> str:
    return "".join(e["text"] for e in events if e["type"] == "token")


def cfg_for(model_url: str, mcp_url: str | None, cfg_extra: dict[str, Any] | None = None, **gateway: Any) -> KamuConfig:
    g = {"cli": {"enabled": True}, "max_tool_calls": 8, "request_timeout": 30, "tool_timeout": 5, **gateway}
    data: dict[str, Any] = {
        "model": {"backend": "llama-swap", "id": "fake-model", "base_url": model_url, "context_window": 32768},
        "gateway": g,
        "firewall": {"enabled": False},
        "mcp": [],
    }
    if mcp_url:
        data["mcp"] = [
            {
                "name": "mail",
                "url": mcp_url,
                "bearer_credential": "mail-token",
                "timeout": 5,
                "status_key": "mail",
                "status_tool": "list_accounts",
            }
        ]
    data.update(cfg_extra or {})
    return KamuConfig.model_validate(data)


@contextlib.asynccontextmanager
async def harness(
    tmp: Path,
    *,
    policy: dict[str, Any] | None = None,
    lifecycle: bool = True,
    wake_delay: float = 0.05,
    mcp: bool = True,
    mcp_url: str | None = None,
    state_dir: Path | None = None,
    cfg_extra: dict[str, Any] | None = None,
    providers_extra: dict[str, Any] | None = None,
    **gateway: Any,
) -> AsyncIterator[H]:
    tmp.mkdir(parents=True, exist_ok=True)
    creds = tmp / "creds"
    creds.mkdir(exist_ok=True, mode=0o700)
    (creds / "mail-token").write_text(TOKEN)
    (creds / "mail-token").chmod(0o600)
    (creds / "memory-key").write_text(MEMORY_KEY)
    (creds / "memory-key").chmod(0o600)
    phone = TestDevice.new("phone")
    write_registry(tmp / "devices.json", [phone, TestDevice.new("old", revoked=True)])
    (tmp / "prompt.md").write_text("You are a test assistant.")
    fm = FakeModel(lifecycle=Lifecycle(enabled=lifecycle, wake_delay=wake_delay))
    st = FakeMcpState()
    async with contextlib.AsyncExitStack() as stack:
        model_url = await stack.enter_async_context(serve(fm.app()))
        url = mcp_url
        if mcp and url is None:
            app, _ = build_http_app(TOKEN, st)
            url = (await stack.enter_async_context(serve(app))) + "/mcp"
        cfg = cfg_for(model_url, url, cfg_extra, **gateway)
        rt = RuntimePaths(
            state_dir=state_dir or tmp / "state",
            main_socket=str(tmp / "g.sock"),
            cli_socket=str(tmp / "c.sock"),
            policy=tmp / "policy.json",
            system_prompt=tmp / "prompt.md",
            device_registry=tmp / "devices.json",
            credentials_dir=str(creds),
        )
        (tmp / "policy.json").write_text(json.dumps(policy or POLICY))
        gw = build_gateway(cfg, rt, policy=Policy.model_validate(policy or POLICY))
        gw.registry.providers.update(providers_extra or {})
        ready = asyncio.Event()
        stop = asyncio.Event()
        task = asyncio.create_task(run(gw, rt, ready=ready, stop=stop))
        await asyncio.wait_for(ready.wait(), 10)
        h = H(gw, fm, st, rt, phone, tmp)
        try:
            yield h
        finally:
            for c in h.clients:
                await c.close()
            stop.set()
            await asyncio.wait_for(task, 10)
