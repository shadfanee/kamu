"""Split ``<think>...</think>`` blocks out of streamed content.

Some servers return reasoning inline in ``content`` instead of in
``reasoning_content``. Tags may be split across chunks, so the filter holds
back any trailing text that could be the start of a tag.
"""

from __future__ import annotations

OPEN = "<think>"
CLOSE = "</think>"


def _partial_suffix(text: str, tag: str) -> int:
    """Length of the longest suffix of text that is a proper prefix of tag."""
    for n in range(min(len(tag) - 1, len(text)), 0, -1):
        if text.endswith(tag[:n]):
            return n
    return 0


class ThinkFilter:
    def __init__(self) -> None:
        self.in_think = False
        self.buf = ""

    def feed(self, chunk: str) -> tuple[str, str]:
        """Return (visible text, reasoning text) that is safe to emit now."""
        self.buf += chunk
        visible: list[str] = []
        reasoning: list[str] = []
        while True:
            tag = CLOSE if self.in_think else OPEN
            i = self.buf.find(tag)
            if i >= 0:
                (reasoning if self.in_think else visible).append(self.buf[:i])
                self.buf = self.buf[i + len(tag) :]
                self.in_think = not self.in_think
                continue
            # A stray closing tag outside a think block is dropped.
            if not self.in_think:
                j = self.buf.find(CLOSE)
                if j >= 0:
                    visible.append(self.buf[:j])
                    self.buf = self.buf[j + len(CLOSE) :]
                    continue
            hold = max(_partial_suffix(self.buf, tag), 0 if self.in_think else _partial_suffix(self.buf, CLOSE))
            emit, self.buf = (
                (self.buf[: len(self.buf) - hold], self.buf[len(self.buf) - hold :]) if hold else (self.buf, "")
            )
            (reasoning if self.in_think else visible).append(emit)
            break
        return "".join(visible), "".join(reasoning)

    def flush(self) -> tuple[str, str]:
        rest, self.buf = self.buf, ""
        return ("", rest) if self.in_think else (rest, "")
