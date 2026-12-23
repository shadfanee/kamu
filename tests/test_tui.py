"""The interactive kamu-chat (kamu.cli.tui) and its renderer, against the in-process harness."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.styles import default_ui_style, merge_styles

from kamu.cli import render
from kamu.cli.chat import Chat
from kamu.cli.client import KamuClient
from kamu.cli.tui import STYLE, TuiUI

from .harness import harness

SGR = re.compile(r"\x1b\[[0-9;]*m")


def plain(ansi: str) -> str:
    return SGR.sub("", ansi)


# ---- rendering ----------------------------------------------------------------------


def test_markdown_is_formatted_not_literal() -> None:
    out = plain(render.markdown("Some **bold** and `code`.\n\n1. one\n2. two", 60))
    assert "**" not in out and "`" not in out
    assert "Some bold and code." in out
    assert " 1. one" in out and " 2. two" in out


def test_markdown_from_the_model_cannot_drive_the_terminal() -> None:
    out = render.markdown("[click](https://evil.example) \x1b]52;c;ZXZpbA==\x07 \x1b[2J [red]x[/red]", 80)
    assert "\x1b]" not in out  # no hyperlinks (OSC 8), no clipboard writes (OSC 52)
    assert "\x1b[2J" not in out
    assert "[red]x[/red]" in plain(out)  # not read as Rich markup
    assert "https://evil.example" in plain(out)  # the URL stays visible


def test_split_blocks_keeps_code_fences_whole() -> None:
    blocks, rest = render.split_blocks("one\n\n```\na\n\nb\n```\n\ntwo\n\nthr")
    assert blocks == ["one", "```\na\n\nb\n```", "two"]
    assert rest == "thr"
    # Streaming token by token gives the same blocks.
    text = "para *a*\n\n- x\n- y\n\n```py\nz = 1\n\nw = 2\n```\n\nend"
    got: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        done, buf = render.split_blocks(buf)
        got += done
    assert [*got, buf] == ["para *a*", "- x\n- y", "```py\nz = 1\n\nw = 2\n```", "end"]


def test_approval_menu_has_no_background() -> None:
    """prompt_toolkit's default styles (such as "menu") must not leak a background into the menu."""
    ui = TuiUI("sock", color=True)
    ui.queue = [
        {"approval_id": "a", "action": {"tool": "term.run", "args": {"command": "ls"}}, "tainted": True},
        {"approval_id": "b"},
    ]
    merged = merge_styles([default_ui_style(), STYLE])
    styles = {frag[0] for frag in ui._menu()}
    assert "class:approval.selected" in styles
    for style in styles:
        assert not merged.get_attrs_for_style_str(style).bgcolor, style


def test_banner_has_logo_and_facts() -> None:
    out = plain(render.banner({"version": "9.9", "model_id": "m", "context_limit": 32768, "local_approvals": True}, 80))
    assert render.LOGO[0] in out and "v9.9" in out and "32k context" in out and "here or on your phone" in out


# ---- the app ------------------------------------------------------------------------


async def until(pred: Callable[[], bool], timeout: float = 10) -> None:
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.02)


class Recorder(TuiUI):
    """TuiUI that also keeps what it printed into the scrollback, as plain text."""

    def __init__(self) -> None:
        super().__init__("test.sock", color=False)
        self.printed: list[str] = []

    def _write(self, ansi: str) -> None:
        self.printed.append(plain(ansi))

    @property
    def text(self) -> str:
        return "\n".join(self.printed)


async def run_app(tmp_path: Path, keys: Callable[[Recorder, object], object], **gateway: object) -> Recorder:
    async with harness(tmp_path, **gateway) as h:  # type: ignore[arg-type]
        client = await KamuClient.connect(str(h.rt.cli_socket))
        with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
            ui = Recorder()
            chat = Chat(client, ui)
            app = ui.build(chat)
            reader = asyncio.create_task(chat.reader())
            run = asyncio.create_task(app.run_async())
            await until(lambda: app.is_running and ui.banner_shown)
            await keys(ui, (inp, h))  # type: ignore[misc]
            if app.is_running:
                app.exit()
            await run
            reader.cancel()
        await client.close()
        return ui


async def test_app_chat_renders_markdown(tmp_path: Path) -> None:
    async def keys(ui: Recorder, ctx: object) -> None:
        inp, _h = ctx  # type: ignore[misc]
        inp.send_text("say **hi**")
        inp.send_text("\r")
        await until(lambda: not ui.busy and "You said" in ui.text)

    ui = await run_app(tmp_path, keys)
    assert "> say **hi**" in ui.text  # your message, as typed
    assert "● You said: say hi" in ui.text  # the reply, formatted
    assert ui.context and ui.context["used"] > 0


async def test_app_slash_suggestions_and_tab(tmp_path: Path) -> None:
    async def keys(ui: Recorder, ctx: object) -> None:
        inp, _h = ctx  # type: ignore[misc]
        inp.send_text("/he")
        await until(lambda: ui.input.text == "/he")
        assert [c for c, _ in ui.suggestions()] == ["/help"]
        inp.send_text("\t")
        await until(lambda: ui.input.text == "/help")
        inp.send_text("\r")
        await until(lambda: "/approvals" in ui.text)

    ui = await run_app(tmp_path, keys)
    assert "/stop" in ui.text


async def test_app_approves_from_the_menu(tmp_path: Path) -> None:
    async def keys(ui: Recorder, ctx: object) -> None:
        inp, h = ctx  # type: ignore[misc]
        inp.send_text('/tool mail__set_flag {"message_id": "m1", "flag": "done"}\r')
        await until(lambda: bool(ui.queue) and not ui.busy)
        assert ui.choice == 0  # untainted: the cursor starts on "Yes"
        inp.send_text("\r")
        await until(lambda: "The approved action ran" in ui.text)
        assert h.mcp.flags == [{"message_id": "m1", "flag": "done"}]

    ui = await run_app(tmp_path, keys, cli={"enabled": True, "approvals": True})
    assert "Approval needed" in ui.text and not ui.queue


async def test_app_tainted_approval_defaults_to_no(tmp_path: Path) -> None:
    async def keys(ui: Recorder, ctx: object) -> None:
        inp, h = ctx  # type: ignore[misc]
        inp.send_text("/tool mail__list_accounts {}\r")
        await until(lambda: not ui.busy and "list_accounts" in ui.text)
        inp.send_text('/tool mail__set_flag {"message_id": "m1", "flag": "x"}\r')
        await until(lambda: bool(ui.queue) and not ui.busy)
        assert ui.choice == 1
        inp.send_text("\r")
        await until(lambda: "Denied" in ui.text)
        assert h.mcp.flags == []

    await run_app(tmp_path, keys, cli={"enabled": True, "approvals": True})


async def test_app_without_local_approvals_shows_no_menu(tmp_path: Path) -> None:
    async def keys(ui: Recorder, ctx: object) -> None:
        inp, _h = ctx  # type: ignore[misc]
        inp.send_text('/tool mail__set_flag {"message_id": "m1", "flag": "done"}\r')
        await until(lambda: not ui.busy and "Approval needed" in ui.text)
        assert not ui.queue

    ui = await run_app(tmp_path, keys)
    assert "Approve or deny it on your phone" in ui.text


async def test_app_reflows_scrollback_after_resize(tmp_path: Path) -> None:
    long = "word " * 30

    async def keys(ui: Recorder, ctx: object) -> None:
        inp, _h = ctx  # type: ignore[misc]
        inp.send_text(long.strip() + "\r")
        await until(lambda: not ui.busy and "You said" in ui.text)
        # Every printed entry can be drawn again at any width, and re-wraps.
        wide = [plain(make(120)) for make in ui.transcript]
        narrow = [plain(make(40)) for make in ui.transcript]
        assert len(wide) == len(narrow) >= 3
        reply_wide = next(x for x in wide if "You said" in x)
        reply_narrow = next(x for x in narrow if "You said" in x)
        assert reply_narrow.count("\n") > reply_wide.count("\n")
        assert all(len(line) <= 40 for x in narrow for line in x.split("\n"))
        # A burst of resizes leads to a single reflow, once the size settles.
        calls: list[int] = []
        ui.reflow = lambda: calls.append(1)  # type: ignore[method-assign]
        for _ in range(5):
            ui.resized()
        await asyncio.sleep(0.4)
        assert calls == [1]

    await run_app(tmp_path, keys)


def test_status_line_fits_narrow_terminals(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = TuiUI("s", color=False)
    ui.info = {"context_limit": 32768, "local_approvals": True}
    ui.status_msg = {"model": "ready", "tools": {"stopped": False}}
    ui.queue = [{"approval_id": "a"}]
    width = 100
    monkeypatch.setattr(TuiUI, "width", property(lambda self: width))

    def row(w: int) -> str:
        nonlocal width
        width = w
        return "".join(t for _, t, *_ in ui._status_row())

    assert "context 100% left" in row(120) and "? for shortcuts" in row(120)
    for w in (30, 40, 60, 80, 120):
        assert len(row(w)) <= w, (w, row(w))
