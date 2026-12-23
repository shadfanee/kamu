"""Give the terminal kamu-chat's background while it runs, and put yours back.

The app is inline, so it can't paint the whole window itself; the terminal can,
with OSC 10 (text) and OSC 11 (background). The current colors are asked for
first: a terminal that doesn't answer keeps its own, since they couldn't be
restored afterwards.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import sys
import termios
import time
import tty
from collections.abc import Iterator

_COLOR = re.compile(rb"\x1b\](10|11);rgb:([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})")
# Every terminal answers this one ("what are you?"), so nothing waits for the
# timeout just because the color questions were ignored.
_DEVICE = re.compile(rb"\x1b\[\?[0-9;]*c")


def parse(reply: bytes) -> tuple[str, str] | None:
    """(text, background) as #rrggbb from the terminal's answers, or None."""
    found = {m[1]: "#" + b"".join(c[:2] for c in m.groups()[1:]).decode().lower() for m in _COLOR.finditer(reply)}
    return (found[b"10"], found[b"11"]) if len(found) == 2 else None


def _query(fd_in: int, fd_out: int, timeout: float) -> tuple[str, str] | None:
    old = termios.tcgetattr(fd_in)
    reply = b""
    try:
        tty.setcbreak(fd_in)
        os.write(fd_out, b"\x1b]10;?\x07\x1b]11;?\x07\x1b[c")
        end = time.monotonic() + timeout
        while not _DEVICE.search(reply) and (left := end - time.monotonic()) > 0:
            if select.select([fd_in], [], [], left)[0]:
                chunk = os.read(fd_in, 1024)
                if not chunk:
                    break
                reply += chunk
    finally:
        termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
    return parse(reply)


def _set(fg: str, bg: str) -> bytes:
    return f"\x1b]10;{fg}\x07\x1b]11;{bg}\x07".encode()


@contextlib.contextmanager
def terminal_colors(
    fg: str, bg: str, *, fd_in: int | None = None, fd_out: int | None = None, timeout: float = 0.5
) -> Iterator[bool]:
    """Use ``fg`` on ``bg`` inside the block. Yields whether the terminal took it."""
    before = None
    with contextlib.suppress(OSError, ValueError, termios.error):
        fd_in = sys.stdin.fileno() if fd_in is None else fd_in
        fd_out = sys.stdout.fileno() if fd_out is None else fd_out
        if os.isatty(fd_in) and os.isatty(fd_out):
            before = _query(fd_in, fd_out, timeout)
    if before is None or fd_out is None:
        yield False
        return
    try:
        os.write(fd_out, _set(fg, bg))
        yield True
    finally:
        # The old colors, then "back to the profile's" for terminals that know it.
        with contextlib.suppress(OSError):
            os.write(fd_out, _set(*before) + b"\x1b]110\x07\x1b]111\x07")
