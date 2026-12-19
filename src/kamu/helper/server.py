"""Socket front end for kamu-helper: one JSON request per line, one JSON reply per line."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import struct
from typing import Any

from kamu.gateway.server import systemd_sockets
from kamu.helper.core import Helper, Peer

log = logging.getLogger("kamu.helper")

MAX_REQUEST_BYTES = 512 * 1024
IDLE_TIMEOUT = 120


def peer_of(writer: asyncio.StreamWriter) -> Peer | None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    return Peer(uid=uid, gid=gid, pid=pid)


async def handle_connection(
    helper: Helper, kind: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    peer = peer_of(writer)
    try:
        if peer is None:
            return
        while True:
            try:
                line = await asyncio.wait_for(reader.readuntil(b"\n"), IDLE_TIMEOUT)
            except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
                return
            except asyncio.LimitOverrunError:
                writer.write(b'{"ok":false,"error":"too_large"}\n')
                await writer.drain()
                return
            try:
                req: Any = json.loads(line)
            except ValueError:
                req = None
            if not isinstance(req, dict):
                resp: dict[str, Any] = {"ok": False, "error": "bad_request"}
            else:
                resp = await helper.handle(kind, peer, req)
            if isinstance(req, dict) and isinstance(req.get("id"), (str, int)):
                resp["id"] = req["id"]
            writer.write(json.dumps(resp, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await writer.wait_closed()


async def serve(helper: Helper, sockets: dict[str, socket.socket]) -> list[asyncio.Server]:
    servers = []
    for kind, sock in sockets.items():
        if kind not in ("admin", "app"):
            log.warning("ignoring unknown socket %s", kind)
            continue

        async def cb(r: asyncio.StreamReader, w: asyncio.StreamWriter, kind: str = kind) -> None:
            await handle_connection(helper, kind, r, w)

        servers.append(await asyncio.start_unix_server(cb, sock=sock, limit=MAX_REQUEST_BYTES))
        log.info("listening on the %s socket", kind)
    return servers


def bind(path: str, mode: int = 0o660, group: str | None = None) -> socket.socket:
    """Self-bind (tests and manual runs). In production systemd creates the sockets."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        s.bind(path)
    finally:
        os.umask(old)
    os.chmod(path, mode)
    if group:
        import grp

        os.chown(path, -1, grp.getgrnam(group).gr_gid)
    s.listen(16)
    return s


def activated() -> dict[str, socket.socket]:
    return systemd_sockets()
