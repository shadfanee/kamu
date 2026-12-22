"""Running one command in the workspace.

The command runs through the shell in its own session, with a minimal
environment, no input, and a time limit. When it ends, times out or is
cancelled (``/stop``), its whole process group is killed; under systemd
(``sweep``) every other process of the service's user is killed too, so
nothing started in the background outlives the command. The sandbox itself
(no network, read-only system, limits) comes from the systemd unit.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import signal
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("kamu.term")

_CONTROL = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]|[\x00-\x08\x0b-\x1f\x7f]")


@dataclass(frozen=True)
class RunLimits:
    timeout: int = 120
    timeout_max: int = 600
    output_max_chars: int = 12_000
    shell: str = "/bin/bash"


@dataclass
class RunResult:
    exit_code: int | None
    seconds: float
    output: str
    killed: str | None = None  # why it was killed, if it was
    sha256: str = ""


class Output:
    """Keeps the start and the end of a command's output, within a budget."""

    def __init__(self, limit: int) -> None:
        self.head_limit = limit // 2
        self.tail_limit = limit - self.head_limit
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0
        self.hash = hashlib.sha256()

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        self.hash.update(chunk)
        room = self.head_limit - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            self.tail += chunk
            if len(self.tail) > self.tail_limit * 2:
                del self.tail[: len(self.tail) - self.tail_limit]

    def text(self) -> str:
        tail = bytes(self.tail[-self.tail_limit :]) if self.tail else b""
        dropped = self.total - len(self.head) - len(tail)
        head_s = _clean(bytes(self.head).decode("utf-8", "replace"))
        tail_s = _clean(tail.decode("utf-8", "replace"))
        if dropped > 0:
            return f"{head_s}\n[... {dropped} bytes of output left out ...]\n{tail_s}"
        return head_s + tail_s


def _clean(text: str) -> str:
    """No terminal escapes or control characters (they could rewrite what the user sees)."""
    return _CONTROL.sub("", text.replace("\r\n", "\n"))


def _kill_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def sweep() -> int:
    """Kill every process of this user but this one. Only for a dedicated service user."""
    me, uid, n = os.getpid(), os.getuid(), 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            if os.stat(f"/proc/{entry}").st_uid != uid:
                continue
            os.kill(int(entry), signal.SIGKILL)
            n += 1
        except (OSError, ValueError):
            continue
    return n


async def _exited(proc: asyncio.subprocess.Process) -> None:
    """Until the process has exited. (``proc.wait()`` also waits for its pipes to close,
    which a process left in the background can hold open.)"""
    while proc.returncode is None:  # noqa: ASYNC110 (wait() would block on the pipes)
        await asyncio.sleep(0.05)


class Runner:
    def __init__(self, limits: RunLimits | None = None, *, sweep_after: bool = False, home: str | None = None) -> None:
        self.limits = limits or RunLimits()
        self.sweep_after = sweep_after
        self.home = home
        self.lock = asyncio.Lock()

    def env(self, cwd: Path) -> dict[str, str]:
        home = self.home or str(cwd)
        return {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": home,
            "XDG_CACHE_HOME": f"{home}/.cache",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "CI": "1",
        }

    async def run(self, command: str, cwd: Path, timeout: int | None = None) -> RunResult:
        if self.lock.locked():
            raise RuntimeError("another command is still running; wait for it or stop it")
        async with self.lock:
            return await self._run(command, cwd, timeout)

    async def _run(self, command: str, cwd: Path, timeout: int | None) -> RunResult:
        lim = self.limits
        limit = max(1, min(timeout or lim.timeout, lim.timeout_max))
        if self.home:
            await asyncio.to_thread(os.makedirs, self.home, 0o700, True)
        out = Output(lim.output_max_chars)
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            lim.shell,
            "-c",
            command,
            cwd=str(cwd),
            env=self.env(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        killed: str | None = None

        async def pump() -> None:
            assert proc.stdout is not None
            while chunk := await proc.stdout.read(65536):
                out.add(chunk)

        reader = asyncio.create_task(pump())
        try:
            async with asyncio.timeout(limit):
                await _exited(proc)
            # Something left in the background may hold the output open: it is killed below.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await asyncio.shield(reader)
        except TimeoutError:
            killed = f"time limit of {limit}s"
        except asyncio.CancelledError:
            killed = "stopped"
            raise
        finally:
            # The command's whole session goes, finished or not: nothing keeps running.
            _kill_group(proc.pid, signal.SIGTERM)
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(3):
                        await _exited(proc)
            _kill_group(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            if self.sweep_after:
                sweep()
            # The pipe closes once everything holding it is gone; don't wait forever for that.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(5):
                    await _exited(proc)
                    await asyncio.shield(reader)
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
            log.info(
                "command done: exit=%s killed=%s seconds=%.1f output_sha256=%s",
                proc.returncode,
                killed,
                time.monotonic() - t0,
                out.hash.hexdigest()[:16],
            )
        return RunResult(proc.returncode, time.monotonic() - t0, out.text(), killed, out.hash.hexdigest())
