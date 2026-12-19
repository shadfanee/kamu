"""Unix socket server for the gateway.

Under systemd the sockets come from socket units (``LISTEN_FDS``), so systemd
sets their owner, group and mode and the gateway needs no extra groups. In dev
mode the gateway binds the paths itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import stat
import struct
from pathlib import Path

from pydantic import BaseModel

from kamu.gateway.core import Gateway, SocketKind
from kamu.protocol import messages as m

log = logging.getLogger("kamu.server")

SEND_QUEUE = 4096
SD_LISTEN_FDS_START = 3


class Connection:
    def __init__(self, kind: SocketKind, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.kind: SocketKind = kind
        self.reader = reader
        self.writer = writer
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=SEND_QUEUE)
        self._closed = False
        self.peer_uid = _peer_uid(writer)

    @property
    def closed(self) -> bool:
        return self._closed

    def send(self, msg: BaseModel) -> None:
        if self._closed:
            return
        try:
            self.queue.put_nowait(m.encode(msg))
        except asyncio.QueueFull:
            log.warning("dropping a %s connection that is not reading", self.kind)
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(asyncio.QueueFull):
            self.queue.put_nowait(None)

    async def write_loop(self) -> None:
        try:
            while True:
                data = await self.queue.get()
                if data is None:
                    break
                self.writer.write(data)
                await self.writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self._closed = True
            with contextlib.suppress(Exception):
                self.writer.close()


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", creds)
    return int(uid)


async def handle_connection(
    gw: Gateway, kind: SocketKind, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    conn = Connection(kind, reader, writer)
    writer_task = asyncio.create_task(conn.write_loop())
    gw.connected(conn)
    try:
        while not conn.closed:
            try:
                line = await reader.readuntil(b"\n")
            except asyncio.IncompleteReadError:
                break
            except asyncio.LimitOverrunError:
                conn.send(m.Error(code=m.ErrorCode.TOO_LARGE))
                break
            except (ConnectionError, OSError):
                break
            if line.strip():
                try:
                    await gw.handle_line(conn, line)
                except Exception:
                    log.exception("error handling a message")
                    conn.send(m.Error(code=m.ErrorCode.INTERNAL))
    finally:
        gw.disconnected(conn)
        conn.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer_task, 2)


def systemd_sockets() -> dict[str, socket.socket]:
    """Sockets passed by systemd socket activation, by FileDescriptorName."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return {}
    n = int(os.environ.get("LISTEN_FDS", "0"))
    names = os.environ.get("LISTEN_FDNAMES", "").split(":")
    out = {}
    for i in range(n):
        fd = SD_LISTEN_FDS_START + i
        name = names[i] if i < len(names) and names[i] else f"fd{i}"
        out[name] = socket.socket(fileno=fd)
    for k in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(k, None)
    return out


def bind_socket(path: str, mode: int) -> socket.socket:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        if stat.S_ISSOCK(p.lstat().st_mode):
            p.unlink()
        else:
            raise RuntimeError(f"{path} exists and is not a socket")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        s.bind(path)
    finally:
        os.umask(old)
    os.chmod(path, mode)
    s.listen(16)
    return s


async def serve(gw: Gateway, main_path: str, cli_path: str | None, mode: int) -> list[asyncio.Server]:
    passed = systemd_sockets()
    servers = []
    plan: list[tuple[SocketKind, str | None, socket.socket | None]] = [("main", main_path, passed.get("gateway"))]
    if cli_path:
        plan.append(("cli", cli_path, passed.get("cli")))
    for kind, path, sock in plan:
        if sock is None:
            assert path is not None
            sock = bind_socket(path, mode)
            log.info("listening on %s (%s socket)", path, kind)
        else:
            log.info("using systemd-provided %s socket", kind)
        sock.setblocking(False)

        async def handler(r: asyncio.StreamReader, w: asyncio.StreamWriter, _k: SocketKind = kind) -> None:
            await handle_connection(gw, _k, r, w)

        servers.append(await asyncio.start_unix_server(handler, sock=sock, limit=m.MAX_LINE_BYTES + 1))
    return servers
