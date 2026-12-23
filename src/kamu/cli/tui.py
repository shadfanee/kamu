"""The interactive kamu-chat: an inline terminal app in the style of Claude Code.

Finished output (your messages, rendered replies, tool calls, cards) is printed
into the terminal's normal scrollback. Below it a small live area holds the
reply being written, a spinner, the input box and a status line. Approvals
replace the input box with a menu.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import textwrap
import time
from collections.abc import Callable
from typing import Any

from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_focus
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    FormattedTextControl,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.processors import Processor, Transformation, TransformationInput
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.renderer import print_formatted_text as print_to
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from kamu.cli import render
from kamu.cli.chat import COMMANDS, Chat
from kamu.cli.client import KamuClient, clean
from kamu.cli.termcolors import terminal_colors

# Printed entries kept for redrawing after a resize, and how long the size must
# stay the same before redrawing.
CLEAR = "\x1b[H\x1b[2J\x1b[3J"  # the screen and its scrollback
MAX_TRANSCRIPT = 2000
RESIZE_SETTLE = 0.15

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
PLACEHOLDER = 'Ask Kamu anything, e.g. "anything important in my email today?"'

STYLE = Style.from_dict(
    {
        "border": "#ffffff",
        "border.approval": render.WARN,
        "prompt": "#ffffff bold",
        "placeholder": "#7d8096 italic",
        "hint": render.MUTED,
        "spinner": render.ACCENT,
        "spinner.text": f"{render.ACCENT}",
        "spinner.meta": render.MUTED,
        "suggest": render.FG,
        "suggest.selected": f"{render.ACCENT} bold",
        "suggest.meta": render.MUTED,
        "status.ok": render.OK,
        "status.warn": render.WARN,
        "status.err": render.ERR,
        "status.muted": render.MUTED,
        # Not "menu.*": prompt_toolkit's own "menu" style has a gray background, which these would inherit.
        "approval.title": f"{render.WARN} bold",
        "approval.tool": f"{render.ACCENT} bold",
        "approval.args": "",
        "approval.warn": render.WARN,
        "approval.add": render.OK,
        "approval.del": render.ERR,
        "approval.selected": f"bg:{render.CHIP} #ffffff bold",
        "approval.option": "",
        "approval.hint": render.MUTED,
    }
)


class _Placeholder(Processor):
    def apply_transformation(self, ti: TransformationInput) -> Transformation:
        if ti.document.text == "" and ti.lineno == 0:
            room = max(1, ti.width - 1)
            text = PLACEHOLDER if len(PLACEHOLDER) <= room else PLACEHOLDER[: room - 1] + "…"
            return Transformation([("class:placeholder", text)])
        return Transformation(ti.fragments)


def _len(fragments: StyleAndTextTuples) -> int:
    return sum(get_cwidth(t) for _, t, *_ in fragments)


class TuiUI:
    def __init__(self, socket: str, color: bool) -> None:
        self.socket = socket
        self.color = color
        self.chat: Chat | None = None
        self.app: Application[None] | None = None
        self.info: dict[str, Any] = {}
        self.status_msg: dict[str, Any] = {}
        self.context: dict[str, Any] | None = None
        self.banner_shown = False
        # The reply being written.
        self.busy = False
        self.started = 0.0
        self.activity = "Thinking"
        self.buf = ""
        self.first_block = True
        self.reasoning_buf = ""
        # Approval menu.
        self.queue: list[dict[str, Any]] = []
        self.choice = 0
        # Input.
        self.suggest_index = 0
        self.show_shortcuts = False
        self.ctrl_c_at = 0.0
        self.flash: tuple[str, float] | None = None
        self.input = Buffer(multiline=True, history=InMemoryHistory(), on_text_changed=self._text_changed)
        # What has been printed above the app, to print again after a resize.
        self.transcript: list[Callable[[int], str]] = []
        self._reflow_handle: asyncio.TimerHandle | None = None

    # ---- output into the scrollback ----------------------------------------------
    #
    # Everything printed above the app is kept as a function of the terminal
    # width. When the window is resized the terminal re-wraps what is on screen
    # on its own, which breaks the app's idea of where it was drawn; so after a
    # resize the screen is cleared and everything is printed again at the new
    # width (see reflow).

    @property
    def width(self) -> int:
        if self.app is not None:
            with contextlib.suppress(Exception):
                return int(self.app.output.get_size().columns)
        return 100

    def put(self, make: Callable[[int], str]) -> None:
        """Print something into the scrollback, and remember how to redraw it."""
        self.transcript.append(make)
        del self.transcript[:-MAX_TRANSCRIPT]
        self._write(make(self.width))

    def _write(self, ansi: str) -> None:
        print_formatted_text(ANSI(ansi), style=STYLE, color_depth=_color_depth(), output=self._output())

    def _output(self) -> Any:
        return self.app.output if self.app is not None else None

    def invalidate(self) -> None:
        if self.app is not None:
            self.app.invalidate()

    def resized(self) -> None:
        """Called on every SIGWINCH; reflows once the size stops changing."""
        if self._reflow_handle is not None:
            self._reflow_handle.cancel()
        loop = asyncio.get_running_loop()
        self._reflow_handle = loop.call_later(RESIZE_SETTLE, self.reflow)

    def reflow(self) -> None:
        """Clear the screen (and its scrollback) and print the transcript again."""
        self._reflow_handle = None
        if self.app is None or not self.app.is_running:
            return
        app = self.app

        def redraw() -> None:
            out = app.output
            out.write_raw(CLEAR)
            w = int(out.get_size().columns)
            for make in self.transcript:
                print_to(out, ANSI(make(w) + "\n"), STYLE, color_depth=_color_depth())
            out.flush()

        self._run(run_in_terminal(redraw))

    # ---- UI protocol (called by Chat) ------------------------------------------------

    def _banner(self) -> Callable[[int], str]:
        info = {**self.info, "socket": self.socket}
        return lambda w: render.banner(info, w, self.color) + "\n"

    def session(self, info: dict[str, Any]) -> None:
        self.info = info
        if not self.banner_shown:
            self.banner_shown = True
            self.put(self._banner())
        self.invalidate()

    def status(self, status: dict[str, Any]) -> None:
        self.status_msg = status
        if self.busy and status.get("model") == "waking":
            self.activity = "Waking the model"
        self.invalidate()

    def waking(self) -> None:
        self.activity = "Waking the model"
        self.invalidate()

    def user(self, text: str) -> None:
        c = self.color
        self.put(lambda w: render.user_echo(text, w, c) + "\n")
        self.busy = True
        self.started = time.monotonic()
        self.activity = "Thinking"
        self.buf = ""
        self.first_block = True
        self.reasoning_buf = ""
        self.invalidate()

    def token(self, text: str) -> None:
        self._flush_reasoning()
        self.activity = "Writing"
        self.buf += text
        blocks, self.buf = render.split_blocks(self.buf)
        for b in blocks:
            self._emit_block(b)
        self.invalidate()

    def reasoning(self, text: str) -> None:
        self.reasoning_buf += text
        self.activity = "Thinking"
        self.invalidate()

    def _flush_reasoning(self) -> None:
        text, c = self.reasoning_buf.strip(), self.color
        if text:
            self.put(lambda w: render.note("∴ Thinking", "italic grey50", w, c))
            self.put(lambda w: render.gutter(_dim(render.markdown(text, w - 2, c)), "  "))
        self.reasoning_buf = ""

    def _emit_block(self, block: str) -> None:
        if not block.strip():
            return
        first, c = ("● " if self.first_block else "  "), self.color
        self.put(lambda w: render.gutter(render.markdown(block, w - 2, c), first) + "\n")
        self.first_block = False

    def _flush_text(self) -> None:
        self._flush_reasoning()
        if self.buf.strip():
            self._emit_block(self.buf)
        self.buf = ""

    def _result(self, text: str, style: str) -> None:
        c = self.color
        self.put(lambda w: render.result_line(text, style, w, c) + "\n")

    def tool(self, ev: dict[str, Any]) -> None:
        self._flush_text()
        phase = ev.get("phase")
        name, args, c = str(ev.get("tool", "?")), ev.get("args"), self.color
        if phase != "done":
            self.put(lambda w: render.tool_line(name, args, w, c))
        if phase == "run":
            self.activity = f"Running {clean(name)}"
        elif phase == "done":
            if ev.get("ok"):
                self._result("done", render.MUTED)
            else:
                self._result(f"failed: {ev.get('detail') or 'error'}", render.ERR)
            self.activity = "Thinking"
        elif phase == "refused":
            self._result(f"refused: {ev.get('detail') or ''}", render.ERR)
        elif phase == "draft":
            self._result("shown as a draft below (not sent)", render.MUTED)
        elif phase == "approval":
            self._result("needs your approval", render.WARN)
        # A fresh "●" for the text that follows a tool call.
        self.first_block = True
        self.invalidate()

    def reply_done(self, context: dict[str, Any] | None) -> None:
        self._flush_text()
        if context:
            self.context = context
        self._stop_busy()

    def reply_failed(self, text: str) -> None:
        self._flush_text()
        c, style = self.color, (render.ERR if text != "interrupted" else render.MUTED)
        self.put(lambda w: render.result_line(text, style, w, c))
        self._stop_busy()

    def _stop_busy(self) -> None:
        if self.busy:
            secs = time.monotonic() - self.started
            if secs >= 5:
                label, c = f"  {_fmt_secs(secs)}", self.color
                self.put(lambda w: render.note(label, "grey35", w, c) + "\n")
        self.busy = False
        self.invalidate()

    def draft(self, msg: dict[str, Any]) -> None:
        self._flush_text()
        c = self.color
        self.put(lambda w: render.draft_card(msg, w, c))
        self.invalidate()

    def approval(self, msg: dict[str, Any]) -> None:
        self._flush_text()
        local, c = bool(self.info.get("local_approvals")), self.color
        self.put(lambda w: render.approval_card(msg, w, local, c))
        if local and all(q.get("approval_id") != msg.get("approval_id") for q in self.queue):
            self.queue.append(msg)
            if len(self.queue) == 1:
                self.choice = 1 if msg.get("tainted") else 0  # tainted: the cursor starts on Deny
                self._focus_menu()
        self.invalidate()

    def approval_closed(self, approval_id: str) -> None:
        self.queue = [q for q in self.queue if q.get("approval_id") != approval_id]
        if not self.queue:
            self._focus_input()
        self.invalidate()

    def notice(self, text: str, style: str = "muted") -> None:
        styles = {"muted": render.MUTED, "err": render.ERR, "warn": render.WARN, "ok": render.OK}
        st, c = styles.get(style, style), self.color
        self.put(lambda w: render.note(text, st, w, c))
        self.invalidate()

    def lines(self, rows: list[tuple[str, str]]) -> None:
        for style, text in rows:
            self.notice(text, style or "default")

    def new_conversation(self, clear: bool) -> None:
        self.queue.clear()
        self.context = None
        if clear:
            self.transcript = [self._banner()]
            self.reflow()
        self.notice("New conversation.", "muted")
        self._focus_input()

    # ---- live area ----------------------------------------------------------------------

    def _live(self) -> StyleAndTextTuples:
        if not self.buf.strip():
            return []
        md = render.markdown(self.buf, self.width - 2, self.color)
        lines = render.gutter(md, "● " if self.first_block else "  ").split("\n")
        rows = 24
        if self.app is not None:
            with contextlib.suppress(Exception):
                rows = int(self.app.output.get_size().rows)
        keep = max(3, rows - 10)
        if len(lines) > keep:
            lines = lines[-keep:]
        return list(ANSI("\n".join(lines)).__pt_formatted_text__())

    def _spinner(self) -> StyleAndTextTuples:
        secs = time.monotonic() - self.started
        glyph = SPINNER[int(secs * 10) % len(SPINNER)]
        return [
            ("class:spinner", f"{glyph} "),
            ("class:spinner.text", f"{self.activity}…"),
            ("class:spinner.meta", f" ({_fmt_secs(secs)} · esc to interrupt)"),
        ]

    # ---- input box ------------------------------------------------------------------------

    def _text_changed(self, _buf: Buffer) -> None:
        self.suggest_index = 0
        self.show_shortcuts = False

    def suggestions(self) -> list[tuple[str, str]]:
        text = self.input.text
        if not text.startswith("/") or " " in text or "\n" in text:
            return []
        return [(c, d) for c, d in COMMANDS if c.startswith(text)]

    def _suggest_view(self) -> StyleAndTextTuples:
        out: StyleAndTextTuples = []
        for i, (c, d) in enumerate(self.suggestions()):
            sel = i == self.suggest_index
            out.append(("class:suggest.selected" if sel else "class:suggest", f"  {c:<12}"))
            out.append(("class:suggest.meta", f" {d}\n"))
        return [*out[:-1], (out[-1][0], out[-1][1].rstrip("\n"))] if out else out

    def _status_left(self) -> StyleAndTextTuples:
        if self.flash and time.monotonic() < self.flash[1]:
            return [("class:status.warn", f"  {self.flash[0]}")]
        if self.input.text == "" and not self.busy:
            return [("class:hint", "  ? for shortcuts")]
        if "\n" in self.input.text:
            return [("class:hint", "  enter to send · alt+enter for a new line")]
        return []

    def _status_right(self, level: int) -> StyleAndTextTuples:
        """The right side; ``level`` 0 is the full text, 1 shorter, 2 the least."""
        sep = ("class:status.muted", "  ·  " if level == 0 else " · ")
        out: StyleAndTextTuples = []
        model = str(self.status_msg.get("model", "unknown"))
        cls = {"ready": "status.ok", "waking": "status.warn", "asleep": "status.muted"}.get(model, "status.muted")
        out.append((f"class:{cls}", "● "))
        if level < 2:
            out.append(("class:status.muted", f"model {model}" if level == 0 else model))
        tools = self.status_msg.get("tools") or {}
        if tools.get("stopped"):
            out += [sep, ("class:status.err", "tools STOPPED" if level < 2 else "STOPPED")]
        limit = (self.context or {}).get("limit") or self.info.get("context_limit")
        if isinstance(limit, int) and limit > 0:
            used = int((self.context or {}).get("used", 0))
            left = max(0, 100 - round(used * 100 / limit))
            cls = "status.err" if left < 10 else "status.warn" if left < 25 else "status.muted"
            text = (
                f"context {left}% left ({render.human_tokens(used)}/{render.human_tokens(limit)})"
                if level == 0
                else f"{left}% context"
                if level == 1
                else f"{left}%"
            )
            if level < 2:
                out.append(sep)
            out.append((f"class:{cls}", text))
        if self.queue:
            n = len(self.queue)
            out += [sep, ("class:status.warn", f"{n} waiting for approval" if level == 0 else f"{n} waiting")]
        out.append(("", "  "))
        return out

    def _status_row(self) -> StyleAndTextTuples:
        """Hint on the left, status on the right; shortened to fit the width."""
        width = self.width
        left = self._status_left()
        for lft in (left, []):
            for level in (0, 1, 2):
                right = self._status_right(level)
                gap = width - _len(lft) - _len(right)
                if gap >= 2 or (level == 2 and not lft):
                    return [*lft, ("", " " * max(1, gap)), *right]
        return []

    def _shortcuts(self) -> StyleAndTextTuples:
        rows = [
            ("/", "commands"),
            ("enter", "send"),
            ("alt+enter or \\ enter", "new line"),
            ("↑ / ↓", "history"),
            ("esc", "interrupt Kamu"),
            ("ctrl+c", "clear input · twice to quit"),
            ("ctrl+l", "redraw the screen"),
        ]
        out: StyleAndTextTuples = []
        for k, d in rows:
            out.append(("class:suggest.selected", f"  {k:<22}"))
            out.append(("class:suggest.meta", f"{d}\n"))
        out[-1] = (out[-1][0], out[-1][1].rstrip("\n"))
        return out

    # ---- approval menu ------------------------------------------------------------------------

    def _menu(self) -> StyleAndTextTuples:
        if not self.queue:
            return []
        req = self.queue[0]
        tool = clean(str((req.get("action") or {}).get("tool", "?")))
        out: StyleAndTextTuples = [
            ("class:approval.title", "Approve this action?"),
            ("class:approval.hint", f"   ({len(self.queue)} waiting)\n" if len(self.queue) > 1 else "\n"),
            ("", "\n"),
            ("", "Kamu wants to run "),
            ("class:approval.tool", tool),
            ("", "\n"),
        ]
        if tool == render.CHANGE_TOOL:
            # The full diff is in the scrollback card above; the menu shows its start.
            styles = {"add": "class:approval.add", "del": "class:approval.del", "warn": "class:approval.warn"}
            for kind, line in render.change_lines(req, 16):
                out.append((styles.get(kind, "class:approval.args"), f"  {line}\n"))
        else:
            for line in render.action_json(req, max_lines=10).split("\n"):
                out.append(("class:approval.args", f"  {line}\n"))
        why = render.approval_reason(req)
        if why:
            out.append(("class:approval.warn", self._wrap(f"Why you're asked: {why}") + "\n"))
        if req.get("tainted"):
            out.append(
                ("class:approval.warn", "⚠ This conversation has read untrusted content (an email or a web page).\n")
            )
            out.append(("class:approval.warn", "  Check that this is really what you asked for.\n"))
        out.append(("", "\n"))
        for i, label in enumerate(("Yes, run it", "No, don't run it")):
            sel = i == self.choice
            out.append(
                (
                    "class:approval.selected" if sel else "class:approval.option",
                    f"{' ❯' if sel else '  '} {i + 1}. {label} ",
                )
            )
            out.append(("", "\n"))
        out.append(("", "\n"))
        out.append(("class:approval.hint", self._wrap("↑/↓ choose · enter confirm · esc decide later (/approvals)")))
        return out

    def _wrap(self, text: str) -> str:
        """Wrap at spaces, to the inside of the menu's box (the window itself breaks words)."""
        return textwrap.fill(text, max(20, self.width - 4))

    def _focus_menu(self) -> None:
        if self.app is not None:
            with contextlib.suppress(ValueError):
                self.app.layout.focus(self.menu_window)

    def _focus_input(self) -> None:
        if self.app is not None:
            with contextlib.suppress(ValueError):
                self.app.layout.focus(self.input_window)

    # ---- app ----------------------------------------------------------------------------------

    def build(self, chat: Chat) -> Application[None]:
        self.chat = chat
        menu_open = Condition(lambda: bool(self.queue))
        no_menu = ~menu_open
        busy = Condition(lambda: self.busy)
        suggesting = Condition(lambda: bool(self.suggestions()))
        shortcuts = Condition(lambda: self.show_shortcuts)

        self.input_window = Window(
            BufferControl(self.input, input_processors=[_Placeholder()]),
            wrap_lines=True,
            height=Dimension(min=1, max=12),
            dont_extend_height=True,
        )
        input_box = _box(
            VSplit([Window(FormattedTextControl([("class:prompt", "❯ ")]), width=2), self.input_window]), "class:border"
        )
        self.menu_window = Window(
            FormattedTextControl(self._menu, focusable=True, show_cursor=False),
            wrap_lines=True,
            dont_extend_height=True,
        )
        menu_box = _box(self.menu_window, "class:border.approval")

        status_row = Window(FormattedTextControl(self._status_row), height=1, wrap_lines=False)
        body = HSplit(
            [
                ConditionalContainer(
                    Window(FormattedTextControl(self._live), wrap_lines=False, dont_extend_height=True),
                    filter=Condition(lambda: bool(self.buf.strip())),
                ),
                ConditionalContainer(Window(FormattedTextControl(self._spinner), height=1), filter=busy),
                ConditionalContainer(Window(height=1), filter=busy),
                ConditionalContainer(menu_box, filter=menu_open),
                ConditionalContainer(input_box, filter=no_menu),
                ConditionalContainer(
                    Window(FormattedTextControl(self._suggest_view), dont_extend_height=True),
                    filter=no_menu & suggesting,
                ),
                ConditionalContainer(
                    Window(FormattedTextControl(self._shortcuts), dont_extend_height=True),
                    filter=no_menu & shortcuts & ~suggesting,
                ),
                ConditionalContainer(status_row, filter=~(no_menu & (suggesting | shortcuts))),
            ]
        )

        kb = KeyBindings()
        in_input = has_focus(self.input) & no_menu
        in_menu = menu_open

        @kb.add("enter", filter=in_input, eager=True)
        def _enter(event: KeyPressEvent) -> None:
            text = self.input.text
            sug = self.suggestions()
            if sug and text not in [c for c, _ in sug]:
                text = sug[min(self.suggest_index, len(sug) - 1)][0]
            elif text.endswith("\\"):
                self.input.document = Document(text[:-1] + "\n")
                return
            line = text.strip()
            if not line:
                return
            if self.busy and not line.startswith("/"):
                self.flash = ("Kamu is still replying: esc to interrupt", time.monotonic() + 3)
                return
            self.input.append_to_history()
            self.input.reset()
            self._run(self._submit(line))

        @kb.add("escape", "enter", filter=in_input)
        @kb.add("c-j", filter=in_input)
        def _newline(event: KeyPressEvent) -> None:
            self.input.insert_text("\n")

        @kb.add("tab", filter=in_input & suggesting)
        def _complete(event: KeyPressEvent) -> None:
            sug = self.suggestions()
            self.input.document = Document(sug[min(self.suggest_index, len(sug) - 1)][0])

        @kb.add("up", filter=in_input & suggesting)
        def _sug_up(event: KeyPressEvent) -> None:
            self.suggest_index = max(0, self.suggest_index - 1)

        @kb.add("down", filter=in_input & suggesting)
        def _sug_down(event: KeyPressEvent) -> None:
            self.suggest_index = min(len(self.suggestions()) - 1, self.suggest_index + 1)

        @kb.add("?", filter=in_input & Condition(lambda: self.input.text == ""))
        def _help(event: KeyPressEvent) -> None:
            self.show_shortcuts = not self.show_shortcuts

        @kb.add("escape", filter=no_menu)
        def _esc(event: KeyPressEvent) -> None:
            if self.busy:
                self._run(chat.cancel())
                self.activity = "Interrupting"
            elif self.show_shortcuts:
                self.show_shortcuts = False
            elif self.input.text.startswith("/"):
                self.input.reset()

        @kb.add("c-c")
        def _ctrl_c(event: KeyPressEvent) -> None:
            now = time.monotonic()
            if self.busy:
                self._run(chat.cancel())
                self.activity = "Interrupting"
            elif self.input.text:
                self.input.reset()
            elif now - self.ctrl_c_at < 2:
                event.app.exit()
            else:
                self.ctrl_c_at = now
                self.flash = ("Press ctrl+c again to quit", now + 2)

        @kb.add("c-d", filter=in_input & Condition(lambda: self.input.text == ""))
        def _ctrl_d(event: KeyPressEvent) -> None:
            event.app.exit()

        @kb.add("c-l")
        def _redraw(event: KeyPressEvent) -> None:
            self.reflow()

        @kb.add("up", filter=in_menu)
        @kb.add("k", filter=in_menu)
        def _m_up(event: KeyPressEvent) -> None:
            self.choice = 0

        @kb.add("down", filter=in_menu)
        @kb.add("j", filter=in_menu)
        def _m_down(event: KeyPressEvent) -> None:
            self.choice = 1

        @kb.add("1", filter=in_menu)
        @kb.add("y", filter=in_menu)
        def _m_yes(event: KeyPressEvent) -> None:
            self.choice = 0
            self._decide()

        @kb.add("2", filter=in_menu)
        @kb.add("n", filter=in_menu)
        def _m_no(event: KeyPressEvent) -> None:
            self.choice = 1
            self._decide()

        @kb.add("enter", filter=in_menu)
        def _m_enter(event: KeyPressEvent) -> None:
            self._decide()

        @kb.add("escape", filter=in_menu)
        def _m_later(event: KeyPressEvent) -> None:
            self.queue.clear()
            self.notice("Left for later: /approvals shows it again (or decide on your phone).")
            self._focus_input()

        self.app = _App(
            self,
            layout=Layout(body, focused_element=self.input_window),
            key_bindings=kb,
            style=STYLE,
            full_screen=False,
            mouse_support=False,
            color_depth=_color_depth(),
            refresh_interval=0.1,
            min_redraw_interval=0.04,
            erase_when_done=True,
        )
        self.app.ttimeoutlen = 0.05  # esc reacts at once
        return self.app

    def _decide(self) -> None:
        if not self.queue or self.chat is None:
            return
        req = self.queue.pop(0)
        decision = "approve" if self.choice == 0 else "deny"
        self._run(self.chat.decide(str(req.get("approval_id")), decision))
        if self.queue:
            self.choice = 1 if self.queue[0].get("tainted") else 0
        else:
            self._focus_input()

    async def _submit(self, line: str) -> None:
        assert self.chat is not None
        if not await self.chat.command(line, wait=False) and self.app is not None:
            self.app.exit()

    def _run(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


_tasks: set[asyncio.Future[Any]] = set()


class _App(Application[None]):
    """An Application that lets the UI redraw its scrollback after a resize."""

    def __init__(self, ui: TuiUI, **kw: Any) -> None:
        super().__init__(**kw)
        self._ui = ui

    def _on_resize(self) -> None:
        # Don't erase and redraw at once: the terminal has re-wrapped the old
        # drawing, so the erase would miss lines. Reflow when resizing stops.
        self._ui.resized()


def _box(content: Any, style: str) -> HSplit:
    """A rounded box around ``content``, as wide as the terminal."""
    return HSplit(
        [
            VSplit(
                [
                    Window(width=1, height=1, char="╭", style=style),
                    Window(height=1, char="─", style=style),
                    Window(width=1, height=1, char="╮", style=style),
                ]
            ),
            VSplit(
                [
                    Window(width=1, char="│", style=style),
                    Window(width=1),
                    content,
                    Window(width=1),
                    Window(width=1, char="│", style=style),
                ]
            ),
            VSplit(
                [
                    Window(width=1, height=1, char="╰", style=style),
                    Window(height=1, char="─", style=style),
                    Window(width=1, height=1, char="╯", style=style),
                ]
            ),
        ]
    )


def _color_depth() -> ColorDepth:
    if os.environ.get("NO_COLOR"):
        return ColorDepth.MONOCHROME
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        return ColorDepth.TRUE_COLOR
    return ColorDepth.DEFAULT


def _fmt_secs(secs: float) -> str:
    s = int(secs)
    return f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s"


def _dim(ansi: str) -> str:
    return "\x1b[2;3m" + ansi.replace("\x1b[0m", "\x1b[0m\x1b[2;3m") + "\x1b[0m"


async def run_tui(client: KamuClient, socket: str, color: bool = True) -> None:
    ui = TuiUI(socket, color)
    chat = Chat(client, ui)
    app = ui.build(chat)
    reader = asyncio.create_task(chat.reader())

    def _closed(_t: asyncio.Task[None]) -> None:
        if app.is_running:
            app.exit()

    reader.add_done_callback(_closed)
    themed = color and _color_depth() is not ColorDepth.MONOCHROME
    try:
        with terminal_colors(render.FG, render.BG) if themed else contextlib.nullcontext():
            # Start on an empty terminal: nothing from before kamu-chat stays above it.
            app.output.write_raw(CLEAR)
            app.output.flush()
            await app.run_async()
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
