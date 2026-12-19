"""A small async client for the gateway socket, shared by kamu-chat and kamu-ctl."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from typing import Any

from kamu.protocol.messages import MAX_LINE_BYTES

FALLBACK_CLI_SOCKET = "/run/kamu/cli.sock"

# Whole CSI and OSC sequences first, then any remaining single control character.
_CTRL = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC (title, hyperlinks, clipboard)
    r"|\x1b[@-Z\\-_]"  # other two-byte escapes
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)


def clean(text: str) -> str:
    """Remove terminal control characters and escape sequences from untrusted text."""
    return _CTRL.sub("", text)


def default_socket(explicit: str | None, config: str | None) -> str:
    if explicit:
        return explicit
    if os.environ.get("KAMU_SOCKET"):
        return os.environ["KAMU_SOCKET"]
    from kamu.config.load import ConfigError, load_config

    try:
        cfg = load_config(config)
    except ConfigError:
        return FALLBACK_CLI_SOCKET
    return cfg.gateway.cli.path if cfg.gateway.cli.enabled else FALLBACK_CLI_SOCKET


class KamuClient:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, path: str) -> KamuClient:
        reader, writer = await asyncio.open_unix_connection(path, limit=MAX_LINE_BYTES + 1)
        return cls(reader, writer)

    async def send(self, obj: dict[str, Any]) -> None:
        self.writer.write(json.dumps(obj).encode() + b"\n")
        await self.writer.drain()

    async def recv(self) -> dict[str, Any] | None:
        line = await self.reader.readline()
        if not line:
            return None
        value = json.loads(line)
        return value if isinstance(value, dict) else {}

    async def wait_for(self, *types: str, timeout: float = 30) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                msg = await self.recv()
                if msg is None:
                    raise ConnectionError("gateway closed the connection")
                if msg.get("type") in types:
                    return msg

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await self.writer.wait_closed()
