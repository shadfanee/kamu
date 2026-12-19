"""Client for the helper's admin socket (kamu-ctl and the control panel use it)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from kamu.helper.server import MAX_REQUEST_BYTES


class HelperUnavailable(Exception):
    pass


class HelperFailed(Exception):
    def __init__(self, resp: dict[str, Any]) -> None:
        super().__init__(resp.get("error", "error"))
        self.code = str(resp.get("error", "error"))
        self.detail = str(resp.get("detail") or "")
        self.problems = [str(p) for p in resp.get("problems") or []]

    def render(self) -> str:
        lines = [f"helper: {self.code}" + (f": {self.detail}" if self.detail else "")]
        lines += [f"  - {p}" for p in self.problems]
        return "\n".join(lines)


async def helper_request(path: str, verb: str, timeout: float = 120, **args: Any) -> Any:
    try:
        reader, writer = await asyncio.open_unix_connection(path, limit=8 * MAX_REQUEST_BYTES)
    except (FileNotFoundError, ConnectionRefusedError):
        raise HelperUnavailable(f"can't connect to the helper at {path}. Is kamu-helper installed?") from None
    except PermissionError:
        raise HelperUnavailable(f"permission denied on {path}. Are you in the admin group?") from None
    try:
        writer.write(json.dumps({"verb": verb, **args}).encode() + b"\n")
        await writer.drain()
        async with asyncio.timeout(timeout):
            line = await reader.readline()
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await writer.wait_closed()
    if not line:
        raise HelperUnavailable("the helper closed the connection")
    resp = json.loads(line)
    if not resp.get("ok"):
        raise HelperFailed(resp)
    return resp.get("result")
