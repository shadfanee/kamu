"""Terminal rendering for kamu-chat: Markdown, the banner, cards.

Everything here turns text into ANSI strings. Text from the model or from tool
output is untrusted: callers pass it through ``clean()`` first, Markdown links
are never turned into terminal hyperlinks, and nothing is read as Rich markup.
"""

from __future__ import annotations

import io
import json
import math
import re
from typing import Any, ClassVar

from rich.box import ROUNDED
from rich.console import Console, ConsoleOptions, RenderableType, RenderResult
from rich.markdown import Heading, ListItem, Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.segment import Segment
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from kamu.cli.client import clean

FG = "#d8dae6"
BG = "#272935"  # slate, not black: the whole window while kamu-chat runs
BAR = "#1c1e27"  # the header bar and your own messages
ACCENT = "#b99cf5"  # violet
ACCENT_DIM = "#655a8c"
CHIP = "#4d4175"  # behind the version and the selected option
WARN = "#f0c38a"
ERR = "#f07a86"
OK = "#8fdc9f"
MUTED = "#9a9db0"

THEME = Theme(
    {
        "markdown.h1": f"bold {ACCENT}",
        "markdown.h2": "bold",
        "markdown.h3": "bold",
        "markdown.h4": "bold italic",
        "markdown.h5": "italic",
        "markdown.h6": "italic dim",
        "markdown.code": f"{ACCENT}",
        "markdown.block_quote": f"italic {MUTED}",
        "markdown.hr": MUTED,
        "markdown.link": f"underline {ACCENT}",
        "markdown.link_url": f"underline {ACCENT_DIM}",
        "markdown.item.bullet": ACCENT,
        "markdown.item.number": ACCENT,
        "accent": ACCENT,
        "muted": MUTED,
        "warn": WARN,
        "err": ERR,
        "ok": OK,
    }
)

# "KAMU" in half blocks, in a field of dots.
LOGO = (
    "⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿",
    "⣿⣿⣿⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⣿⣿⣿",
    "⣿⣿⣿ █▄▀ ▄▀█ █▀▄▀█ █ █ ⣿⣿⣿",
    "⣿⣿⣿ █ █ █▀█ █ ▀ █ █▄█ ⣿⣿⣿",
    "⣿⣿⣿⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣿⣿⣿",
    "⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿",
)
# The letters' colors from left to right, and the dots' from the middle outwards.
LETTERS = ("#f0c38a", "#f0a98a", "#ec8f8c", "#dc7c9c", "#c97fc4", "#b99cf5")
DOTS = ("#a04f93", "#83459a", "#6a3f90", "#4f3878")


class _Heading(Heading):
    LEVEL_ALIGN: ClassVar[dict[str, Any]] = {f"h{i}": "left" for i in range(1, 7)}


class _ListItem(ListItem):
    def render_number(self, console: Console, options: ConsoleOptions, number: int, last_number: int) -> RenderResult:
        """``1.`` rather than ``1``, as written."""
        width = len(str(last_number)) + 3
        lines = console.render_lines(self.elements, options.update(width=options.max_width - width), style=self.style)
        style = console.get_style("markdown.item.number", default="none")
        numeral = Segment(f"{number}.".rjust(width - 1) + " ", style)
        padding = Segment(" " * width, style)
        for i, line in enumerate(lines):
            yield numeral if i == 0 else padding
            yield from line
            yield Segment("\n")


class KamuMarkdown(Markdown):
    elements: ClassVar[dict[str, Any]] = {**Markdown.elements, "heading_open": _Heading, "list_item_open": _ListItem}


def console(width: int, color: bool = True) -> Console:
    return Console(
        file=io.StringIO(),
        width=max(20, width),
        force_terminal=color,
        no_color=not color,
        color_system="truecolor" if color else None,
        theme=THEME,
        legacy_windows=False,
        emoji=False,
        highlight=False,
        soft_wrap=False,
    )


def to_ansi(renderable: RenderableType, width: int, color: bool = True) -> str:
    c = console(width, color)
    c.print(renderable)
    out = c.file.getvalue()  # type: ignore[attr-defined]
    return str(out).rstrip("\n")


def markdown(text: str, width: int, color: bool = True) -> str:
    """Render untrusted Markdown. Links stay as text; no hyperlinks, no markup."""
    md = KamuMarkdown(clean(text), code_theme="ansi_dark", hyperlinks=False, inline_code_theme="ansi_dark")
    out = to_ansi(md, width, color)
    # Rich pads every line to the full width: drop that, so text doesn't wrap
    # oddly when the terminal is made narrower, and drop leading blank lines.
    lines = [_TRAILING.sub(r"\2", line) for line in out.split("\n")]
    while lines and not _SGR.sub("", lines[0]).strip():
        lines.pop(0)
    return "\n".join(lines)


_SGR = re.compile(r"\x1b\[[0-9;]*m")
_TRAILING = re.compile(r"( +)((?:\x1b\[[0-9;]*m)*)$")


def gutter(ansi: str, first: str, rest: str = "  ") -> str:
    """Prefix the first line with ``first`` and the others with ``rest``."""
    lines = ansi.split("\n")
    return "\n".join((first if i == 0 else rest) + line for i, line in enumerate(lines))


_FENCE = re.compile(r"^\s{0,3}(```|~~~)")


def split_blocks(buf: str) -> tuple[list[str], str]:
    """Split streamed Markdown into finished blocks and the unfinished rest.

    A block ends at a blank line outside a code fence, so each block renders
    the same whether it arrives whole or token by token.
    """
    blocks: list[str] = []
    lines = buf.split("\n")
    # The last element is an unfinished line (possibly empty).
    current: list[str] = []
    in_fence = False
    for line in lines[:-1]:
        if _FENCE.match(line):
            in_fence = not in_fence
        if not in_fence and line.strip() == "" and current:
            if any(x.strip() for x in current):
                blocks.append("\n".join(current))
            current = []
            continue
        current.append(line)
    rest = "\n".join([*current, lines[-1]])
    return blocks, rest.lstrip("\n") if not blocks else rest


def logo() -> Text:
    """The name in a warm gradient, in a field of dots that fades outwards."""
    out = Text(no_wrap=True)
    width = len(LOGO[0])
    mid_x, mid_y = (width - 1) / 2, (len(LOGO) - 1) / 2
    for y, row in enumerate(LOGO):
        for x, ch in enumerate(row):
            if ch in "█▀▄":
                out.append(ch, style=LETTERS[x * len(LETTERS) // width])
            else:
                far = math.hypot((x - mid_x) / mid_x, (y - mid_y) / mid_y) / math.sqrt(2)
                out.append(ch, style=DOTS[min(len(DOTS) - 1, int(far * len(DOTS)))])
        if y < len(LOGO) - 1:
            out.append("\n")
    return out


def banner(info: dict[str, Any], width: int, color: bool = True) -> str:
    """The header bar: the logo, the version, the model and the main keys."""
    model = clean(str(info.get("model_id") or "unknown"))
    limit = info.get("context_limit")
    if isinstance(limit, int):
        model += f" · {human_tokens(limit)} context"
    text = Text.assemble(
        ("Kamu ", "bold"),
        (f" v{clean(str(info.get('version', '?')))} ", f"{ACCENT} on {CHIP}"),
        ("\n\nModel  ", MUTED),
        (model, ""),
        ("\n\n/help", ACCENT),
        (" commands   ", MUTED),
        ("?", ACCENT),
        (" shortcuts   ", MUTED),
        ("esc", ACCENT),
        (" interrupt", MUTED),
    )
    bar = Table.grid(padding=(0, 3, 0, 0))
    if width >= 72:  # no room for the logo in a narrow window
        bar.add_row(logo(), text)
    else:
        bar.add_row(text)
    return to_ansi(Padding(bar, (1, 2), style=f"{FG} on {BAR}", expand=True), width, color)


def human_tokens(n: int) -> str:
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"  # window sizes: 32768 is "32k"
    if n >= 1000:
        v = n / 1000
        return f"{v:.0f}k" if v >= 10 or v == int(v) else f"{v:.1f}k"
    return str(n)


def user_echo(text: str, width: int, color: bool = True) -> str:
    """The user's message as it stays in the scrollback."""
    row = Table.grid(padding=(0, 1, 0, 0))
    row.add_row(Text("❯", style=f"bold {ACCENT}"), Text(clean(text)))
    return to_ansi(Padding(row, (0, 1), style=f"{FG} on {BAR}", expand=True), width, color)


def args_preview(args: str | None, limit: int = 120) -> str:
    if not args:
        return ""
    a = clean(args).replace("\n", " ")
    return a if len(a) <= limit else a[: limit - 1] + "…"


def tool_line(tool: str, args: str | None, width: int, color: bool = True) -> str:
    t = Text("● ", style=OK)
    t.append(clean(tool), style="bold")
    t.append("(" + args_preview(args, max(20, width - len(tool) - 6)) + ")", style=MUTED)
    return to_ansi(t, width, color)


def result_line(text: str, style: str, width: int, color: bool = True) -> str:
    t = Text("  ⎿  ", style=MUTED)
    t.append(clean(text), style=style)
    return to_ansi(t, width, color)


def note(text: str, style: str, width: int, color: bool = True) -> str:
    return to_ansi(Text(clean(text), style=style), width, color)


def draft_card(msg: dict[str, Any], width: int, color: bool = True) -> str:
    args = (msg.get("action") or {}).get("arguments") or {}
    body = Table.grid(padding=(0, 1))
    body.add_column(style=MUTED, no_wrap=True)
    body.add_column()
    for key, label in (("to", "To"), ("subject", "Subject")):
        if args.get(key):
            body.add_row(label, Text(clean(str(args[key]))))
    content: list[RenderableType] = [body] if body.row_count else []
    content.append(Text(clean(str(args.get("body", "")))))
    if msg.get("tainted"):
        content.append(
            Text("⚠ This may have been influenced by untrusted content (an email or a web page).", style=WARN)
        )
    grid = Table.grid()
    for c in content:
        grid.add_row(c)
    title = Text("Draft · not sent", style=f"bold {ACCENT}")
    w = min(width, 90)
    return to_ansi(
        Panel(grid, title=title, title_align="left", box=ROUNDED, border_style=ACCENT_DIM, width=w), width, color
    )


def action_json(msg: dict[str, Any], max_lines: int = 16) -> str:
    args = (msg.get("action") or {}).get("arguments")
    try:
        text = json.dumps(args, indent=2, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(args)
    lines = clean(text).split("\n")
    if len(lines) > max_lines:
        lines = [*lines[: max_lines - 1], f"… {len(lines) - max_lines + 1} more lines"]
    return "\n".join(lines)


CHANGE_TOOL = "files.apply_changes"


def change_lines(msg: dict[str, Any], max_lines: int) -> list[tuple[str, str]]:
    """A change set's diff from the approval summary, as (kind, line): kind is
    "add", "del", "head", "warn" or "" (context)."""
    lines = clean(str(msg.get("summary") or "")).split("\n")
    out: list[tuple[str, str]] = []
    for ln in lines:
        if ln.startswith("⚠"):
            kind = "warn"
        elif ln.startswith("+"):
            kind = "add"
        elif ln.startswith("-"):
            kind = "del"
        elif ln.startswith(("create ", "edit ", "move ", "make folder ", "delete ", "@@")) or ln.endswith(
            "in the shared folder:"
        ):
            kind = "head"
        else:
            kind = ""
        out.append((kind, ln))
    if len(out) > max_lines:
        rest = len(out) - max_lines + 1
        warn = [x for x in out[max_lines - 1 :] if x[0] == "warn"]
        out = [*out[: max_lines - 1 - len(warn)], ("", f"… {rest} more lines"), *warn]
    return out


def approval_reason(msg: dict[str, Any]) -> str | None:
    """The reason a normally free web call needs approval, from the request's summary."""
    summary = clean(str(msg.get("summary") or ""))
    head, sep, why = summary.partition(": ")
    if sep and head.startswith("Send to the internet with "):
        return f"it sends this to the internet, and {why}."
    action = msg.get("action") or {}
    if action.get("tool") == "kamu.remember":
        kind = (action.get("arguments") or {}).get("kind") or "general"
        return {
            "private": "Kamu would keep this as a private note: encrypted, and hidden from it except when you approve.",
            "specific": "Kamu would keep this note and use it when you mention its topic.",
        }.get(kind, "Kamu would keep this note and use it in every future conversation.")
    if action.get("tool") == "kamu.recall_private":
        return "Kamu asks to read a private note. It is used for this reply only and not kept."
    if action.get("tool") == CHANGE_TOOL:
        return "Kamu would change files in the shared folder: all of these changes, or none."
    if action.get("tool") == "term.run":
        return "Kamu would run this command in its sandbox: no network, on a scratch copy; your files don't change."
    return None


def approval_card(msg: dict[str, Any], width: int, local: bool, color: bool = True) -> str:
    """The scrollback record of an Act request."""
    tool = clean(str((msg.get("action") or {}).get("tool", "?")))
    grid = Table.grid()
    head = Text("Kamu wants to run ", style="bold")
    head.append(tool, style=f"bold {ACCENT}")
    grid.add_row(head)
    if tool == CHANGE_TOOL:
        styles = {"add": OK, "del": ERR, "head": "bold", "warn": WARN, "": MUTED}
        for kind, line in change_lines(msg, 200):
            grid.add_row(Text(line, style=styles[kind]))
    else:
        grid.add_row(Text(action_json(msg), style=MUTED))
    why = approval_reason(msg)
    if why:
        grid.add_row(Text(f"Why you're asked: {why}", style=WARN))
    if msg.get("tainted"):
        grid.add_row(Text("⚠ This conversation has read untrusted content (an email or a web page).", style=WARN))
    where = "Waiting for your decision below or on your phone." if local else "Approve or deny it on your phone."
    grid.add_row(Text(where, style=MUTED))
    w = min(width, 90)
    title = Text("Approval needed", style=f"bold {WARN}")
    return to_ansi(Panel(grid, title=title, title_align="left", box=ROUNDED, border_style=WARN, width=w), width, color)
