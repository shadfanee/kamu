"""kamu-chat: chat with the gateway from the terminal.

In a terminal it runs an inline app (kamu.cli.tui): replies rendered as
Markdown, an input box with command suggestions, and approval menus. With a
message on the command line, or when stdin/stdout is not a terminal, it prints
plain text instead.

Act approvals can be decided here only when the gateway allows it
(``gateway.cli.approvals``); otherwise they are shown and left to the phone.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import shlex
import signal
import sys
import threading
import uuid
from typing import Any, Protocol

from kamu.cli import render
from kamu.cli.client import KamuClient, clean, default_socket
from kamu.protocol.canonical import action_hash

COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "show commands and shortcuts"),
    ("/status", "model and tool status"),
    ("/approvals", "decide actions waiting for approval"),
    ("/memory", "notes Kamu keeps about you (/memory help)"),
    ("/stop", "stop all tools now"),
    ("/context", "what the model is sent, and how much room it takes"),
    ("/compact", "summarise the older part of this conversation"),
    ("/new", "start a new conversation"),
    ("/clear", "clear the screen and start a new conversation"),
    ("/quit", "leave"),
)

MEMORY_HELP: tuple[tuple[str, str], ...] = (
    ("/memory", "list the notes Kamu keeps about you"),
    ("/memory add <text>", "a general note: in every conversation"),
    ('/memory add --specific "<topic>" <text>', "a topic note: attached when you mention the topic"),
    ('/memory add --private "<label>" <text>', "a private note: encrypted, Kamu sees only the label"),
    ("/memory edit <n> <text>", "change note n's text"),
    ('/memory move <n> general|specific ["<topic>"]|private "<label>"', "change note n's kind"),
    ("/memory show <n>", "show private note n here"),
    ("/memory forget <n>", "delete note n"),
)

NOTIFY_TEXT = {
    "action_done": ("ok", "✓ The approved action ran"),
    "action_failed": ("err", "✗ The approved action failed"),
    "action_denied": ("muted", "✗ Denied: the action did not run"),
    "action_expired": ("muted", "The approval request expired: the action did not run"),
}


class UI(Protocol):
    """What the chat core needs from a front end."""

    def session(self, info: dict[str, Any]) -> None: ...
    def status(self, status: dict[str, Any]) -> None: ...
    def waking(self) -> None: ...
    def token(self, text: str) -> None: ...
    def reasoning(self, text: str) -> None: ...
    def tool(self, ev: dict[str, Any]) -> None: ...
    def reply_done(self, context: dict[str, Any] | None) -> None: ...
    def reply_failed(self, text: str) -> None: ...
    def draft(self, msg: dict[str, Any]) -> None: ...
    def approval(self, msg: dict[str, Any]) -> None: ...
    def approval_closed(self, approval_id: str) -> None: ...
    def notice(self, text: str, style: str = "muted") -> None: ...
    def lines(self, rows: list[tuple[str, str]]) -> None: ...
    def user(self, text: str) -> None: ...
    def new_conversation(self, clear: bool) -> None: ...


class Chat:
    """Protocol state for one terminal session, independent of how it is drawn."""

    def __init__(self, client: KamuClient, ui: UI) -> None:
        self.client = client
        self.ui = ui
        self.conversation = "cli-" + uuid.uuid4().hex[:12]
        self.mine: dict[str, dict[str, Any]] = {}  # this conversation's pending Act requests
        self.pending: str | None = None
        self.done = asyncio.Event()
        self.done.set()
        self.waking_shown = False
        self.got_text = False
        self.last_status: dict[str, Any] = {}
        self.session_info: dict[str, Any] = {}
        self.closed = False
        self._bg: set[asyncio.Task[None]] = set()

    @property
    def local_approvals(self) -> bool:
        return bool(self.session_info.get("local_approvals"))

    async def reader(self) -> None:
        while True:
            msg = await self.client.recv()
            if msg is None:
                self.closed = True
                self.ui.notice("The gateway closed the connection.", "err")
                if self.pending:
                    self.ui.reply_failed("connection closed")
                self.finish()
                return
            self.handle(msg)

    def handle(self, msg: dict[str, Any]) -> None:
        t = msg.get("type")
        mid = msg.get("message_id")
        if t == "session":
            self.session_info = msg
            self.ui.session(msg)
        elif t == "status":
            self.last_status = msg
            self.ui.status(msg)
            if self.pending and msg.get("model") == "waking" and not self.waking_shown and not self.got_text:
                self.waking_shown = True
                self.ui.waking()
        elif t == "token" and mid == self.pending:
            self.got_text = True
            self.ui.token(clean(str(msg.get("text", ""))).replace("\r", ""))
        elif t == "reasoning" and mid == self.pending:
            self.ui.reasoning(clean(str(msg.get("text", ""))))
        elif t == "tool" and mid == self.pending:
            self.ui.tool(msg)
        elif t == "message_done" and mid == self.pending:
            ctx = msg.get("context")
            self.ui.reply_done(ctx if isinstance(ctx, dict) else None)
            self.finish()
        elif t == "error":
            code = clean(str(msg.get("code")))
            detail = f" ({clean(str(msg['detail']))})" if msg.get("detail") else ""
            if mid is not None and mid == self.pending:
                if code == "context_full":
                    self.ui.reply_failed(
                        "the conversation no longer fits the model's context. Kamu is summarising older "
                        "messages: send it again, or start over with /new"
                    )
                else:
                    self.ui.reply_failed("interrupted" if code == "cancelled" else f"error: {code}{detail}")
                self.finish()
            else:
                self.ui.notice(f"error: {code}{detail}", "err")
        elif t == "memories":
            self.ui.lines(memory_rows(msg))
        elif t == "context":
            self.ui.lines(context_rows(msg))
        elif t == "approval_request":
            if msg.get("conversation_id") != self.conversation:
                return  # Act requests are broadcast to every client; show only this conversation's.
            if msg.get("tier") == "draft":
                self.ui.draft(msg)
            else:
                self.mine[str(msg.get("approval_id"))] = msg
                self.ui.approval(msg)
        elif t == "notify":
            kind = str(msg.get("kind"))
            ref = msg.get("ref_id")
            if kind == "compacted":
                if ref == self.conversation:
                    self.ui.notice("Older messages were summarised to make room. The summary is used from now on.")
            elif kind in ("stopped", "resumed"):
                self.ui.notice(
                    "Tools stopped. Resume with `kamu-ctl resume`." if kind == "stopped" else "Tools resumed.",
                    "warn" if kind == "stopped" else "ok",
                )
            elif isinstance(ref, str) and ref in self.mine:
                req = self.mine.pop(ref)
                self.ui.approval_closed(ref)
                style, text = NOTIFY_TEXT.get(kind, ("muted", clean(kind)))
                tool = clean(str((req.get("action") or {}).get("tool", "")))
                self.ui.notice(f"{text}: {tool}" if tool else text, style)

    def finish(self) -> None:
        self.pending = None
        self.done.set()

    def status_rows(self) -> list[tuple[str, str]]:
        s = self.last_status
        tools = s.get("tools") or {}
        rows = [
            ("", f"model: {clean(str(s.get('model')))}   tools: {'STOPPED' if tools.get('stopped') else 'on'}"),
        ]
        for name, h in sorted((tools.get("servers") or {}).items()):
            rows.append(("", f"  server {clean(name)}: {clean(str(h))}"))
        for w in tools.get("warnings") or []:
            rows.append(("warn", f"  warning: {clean(str(w))}"))
        return rows

    async def send_message(self, text: str, wait: bool = True) -> None:
        self.pending = "m-" + uuid.uuid4().hex[:12]
        self.done.clear()
        self.waking_shown = False
        self.got_text = False
        self.ui.user(text)
        await self.client.send(
            {
                "type": "user_message",
                "conversation_id": self.conversation,
                "message_id": self.pending,
                "device_id": "cli",
                "text": text,
            }
        )
        if wait:
            await self.done.wait()

    async def cancel(self) -> None:
        if self.pending is not None:
            await self.client.send({"type": "cancel", "message_id": self.pending})

    async def decide(self, approval_id: str, decision: str) -> None:
        req = self.mine.get(approval_id)
        if req is None:
            return
        try:
            h = action_hash(req.get("action") or {})
        except ValueError:
            self.ui.notice("This action can't be approved here: decide it on your phone.", "err")
            return
        await self.client.send(
            {"type": "local_approval", "approval_id": approval_id, "decision": decision, "action_hash": h}
        )
        self.ui.notice("Approved: running it…" if decision == "approve" else "Denying…", "muted")

    async def memory(self, args: str) -> None:
        req = parse_memory_command(args)
        if req is None:
            self.ui.lines([("", f"{c:<62} {d}") for c, d in MEMORY_HELP])
            return
        await self.client.send({"type": "memory", **req})

    async def command(self, line: str, wait: bool = True) -> bool:
        """Handle one input line. False means quit."""
        if not line:
            return True
        if line in ("/quit", "/exit"):
            return False
        if line == "/help":
            self.ui.lines([("", f"{c:<11} {d}") for c, d in COMMANDS])
        elif line == "/status":
            await self.client.send({"type": "status_request"})
            await asyncio.sleep(0.2)
            self.ui.lines(self.status_rows())
        elif line == "/stop":
            await self.client.send({"type": "stop", "device_id": "cli"})
            self.ui.notice("Stop sent: all tools are disabled until `kamu-ctl resume`.", "warn")
        elif line == "/approvals":
            if not self.mine:
                self.ui.notice("Nothing is waiting for approval in this conversation.")
            for req in list(self.mine.values()):
                self.ui.approval(req)
        elif line == "/memory" or line.startswith("/memory "):
            await self.memory(line.removeprefix("/memory").strip())
        elif line in ("/context", "/context full"):
            await self.client.send(
                {"type": "context_request", "conversation_id": self.conversation, "full": line.endswith(" full")}
            )
        elif line.startswith("/context "):
            self.ui.notice("Use /context for the sizes, or /context full for the text as well.")
        elif line == "/compact":
            self.ui.notice("Summarising the older part of this conversation…")
            await self.client.send({"type": "compact", "conversation_id": self.conversation})
        elif line in ("/new", "/clear"):
            self.conversation = "cli-" + uuid.uuid4().hex[:12]
            self.mine.clear()
            self.ui.new_conversation(clear=line == "/clear")
        elif line.startswith("/") and " " not in line and not line.startswith("/tool"):
            self.ui.notice("Unknown command. /help lists them. (Resume tools with `kamu-ctl resume`.)")
        else:
            await self.send_message(line, wait=wait)
        return True


def _note_id(value: str) -> int | None:
    return int(value) if value.isascii() and value.isdigit() and int(value) > 0 else None


def parse_memory_command(args: str) -> dict[str, Any] | None:
    """``/memory`` arguments as a ``memory`` request, or None for help. Quote topics and labels."""
    try:
        parts = shlex.split(args)
    except ValueError:
        return None
    if not parts or parts == ["list"]:
        return {"op": "list"}
    op, rest = parts[0], parts[1:]
    if op == "add":
        if rest and rest[0] in ("--specific", "--private"):
            if len(rest) < 3:
                return None
            kind = rest[0].removeprefix("--")
            name = "topic" if kind == "specific" else "label"
            return {"op": "add", "kind": kind, name: rest[1], "text": " ".join(rest[2:])}
        return {"op": "add", "kind": "general", "text": " ".join(rest)} if rest else None
    note = _note_id(rest[0]) if rest else None
    if note is None:
        return None
    if op in ("forget", "show") and len(rest) == 1:
        return {"op": op, "id": note}
    if op == "edit" and len(rest) >= 2:
        return {"op": "edit", "id": note, "text": " ".join(rest[1:])}
    if op == "move" and len(rest) >= 2 and rest[1] in ("general", "specific", "private"):
        req: dict[str, Any] = {"op": "move", "id": note, "kind": rest[1]}
        name = " ".join(rest[2:])
        if rest[1] == "specific" and name:
            req["topic"] = name
        elif rest[1] == "private" and name:
            req["label"] = name
        elif rest[1] == "general" and name:
            return None
        return req
    return None


_KIND_TITLES = (
    ("general", "General (in every conversation)"),
    ("specific", "Specific (attached when you mention the topic)"),
    ("private", "Private (encrypted; Kamu sees only the label and asks you each time)"),
)


def memory_rows(msg: dict[str, Any]) -> list[tuple[str, str]]:
    notes = [n for n in msg.get("notes") or [] if isinstance(n, dict)]
    changed = msg.get("changed")
    op = str(msg.get("op"))
    if op == "show" and msg.get("revealed") is not None:
        note = next((n for n in notes if n.get("id") == changed), {})
        label = clean(str(note.get("label") or ""))
        return [("warn", f"Private note {changed} ({label}): {clean(str(msg['revealed']))}")]
    rows: list[tuple[str, str]] = []
    if op == "add" and changed is not None:
        rows.append(("ok", f"Already kept as note {changed}." if msg.get("detail") else f"Kept as note {changed}."))
    elif op == "forget":
        rows.append(("ok", "Forgotten."))
    elif op in ("edit", "move") and changed is not None:
        rows.append(("ok", f"Note {changed} changed."))
    if op != "list":
        return rows
    if not notes:
        return [("muted", "Kamu keeps no notes about you yet. Add one with /memory add <text>.")]
    for kind, title in _KIND_TITLES:
        group = [n for n in notes if n.get("kind") == kind]
        if not group:
            continue
        rows.append(("bold", title))
        for n in group:
            if kind == "private":
                body = f"{clean(str(n.get('label')))}  (hidden: /memory show {n.get('id')})"
            elif kind == "specific" and n.get("topic"):
                body = f"[{clean(str(n.get('topic')))}] {clean(str(n.get('text')))}"
            else:
                body = clean(str(n.get("text")))
            suffix = "  (from Kamu)" if n.get("source") == "kamu" else ""
            rows.append(("", f"{n.get('id'):>4}. {body}{suffix}"))
    return rows


_PARTS = {
    "instructions": "Instructions",
    "summary": "Summary of older messages",
    "notes": "Notes about you",
    "date": "Today's date",
    "tools": "Tool descriptions",
    "user": "Your messages",
    "assistant": "Kamu's replies and calls",
    "tool": "Tool results",
}
_ROLES = {"user": "You", "assistant": "Kamu", "tool": "Tool result"}


def context_rows(msg: dict[str, Any]) -> list[tuple[str, str]]:
    """The answer to ``/context``: with ``full`` the text first, then the sizes."""
    parts = [p for p in msg.get("parts") or [] if isinstance(p, dict)]
    used, limit = int(msg.get("used") or 0), int(msg.get("limit") or 0)
    rows: list[tuple[str, str]] = []

    def section(title: str, text: Any) -> None:
        rows.append(("bold", f"── {title} ──"))
        rows.append(("", clean(str(text)).strip() + "\n"))

    messages = msg.get("messages")
    if messages is not None:
        for p in parts:
            if p.get("text"):
                section(_PARTS.get(str(p.get("name")), "Other"), p["text"])
        for x in messages:
            section(_ROLES.get(str(x.get("role")), "Other"), x.get("text"))
    pct = f" ({round(used * 100 / limit)}%)" if limit else ""
    head = f"Context: about {render.human_tokens(used)} of {render.human_tokens(limit)} tokens used{pct}"
    rows.append(("bold", head))
    most = max([int(p.get("tokens") or 0) for p in parts], default=0) or 1
    for p in parts:
        n = int(p.get("tokens") or 0)
        name = _PARTS.get(str(p.get("name")), "Other")
        if p.get("count") is not None:
            name += f" ({p['count']})"
        rows.append(("", f"  {name:<32} {render.human_tokens(n):>6}  {'█' * max(1, round(n * 20 / most))}"))
    left_out = int(msg.get("left_out") or 0)
    if left_out:
        rows.append(("warn", f"  {left_out} older messages no longer fit and are not sent. /compact summarises them."))
    if messages is None:
        rows.append(("muted", "  /context full shows the text itself."))
    return rows


class PlainUI:
    """Line output for pipes, one-shot messages and tests."""

    def __init__(self, color: bool) -> None:
        self.color = color

    def out(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    def _c(self, style: str, text: str) -> str:
        codes = {"err": "\033[31m", "warn": "\033[33m", "ok": "\033[32m", "muted": "\033[2m", "bold": "\033[1m"}
        return f"{codes[style]}{text}\033[0m" if self.color and style in codes else text

    def session(self, info: dict[str, Any]) -> None:
        pass

    def status(self, status: dict[str, Any]) -> None:
        pass

    def waking(self) -> None:
        self.out(self._c("muted", "waking the model…\n"))

    def user(self, text: str) -> None:
        self.out(self._c("bold", "kamu › "))

    def token(self, text: str) -> None:
        self.out(text)

    def reasoning(self, text: str) -> None:
        self.out(self._c("muted", text))

    def tool(self, ev: dict[str, Any]) -> None:
        phase = ev.get("phase")
        if phase in ("run", "refused", "approval"):
            extra = f": {clean(str(ev['detail']))}" if ev.get("detail") else ""
            label = {"run": "", "refused": " refused", "approval": " needs approval"}[str(phase)]
            self.out(self._c("muted", f"\n[{clean(str(ev.get('tool')))}{label}{extra}]\n"))

    def reply_done(self, context: dict[str, Any] | None) -> None:
        self.out("\n")

    def reply_failed(self, text: str) -> None:
        self.out(self._c("err", f"\n[{text}]\n"))

    def draft(self, msg: dict[str, Any]) -> None:
        args = (msg.get("action") or {}).get("arguments") or {}
        lines = [
            self._c("bold", "\n┌─ DRAFT (not sent) " + "─" * 40),
            f"│ To:      {clean(str(args.get('to', '')))}",
            f"│ Subject: {clean(str(args.get('subject', '')))}",
            "│",
        ]
        lines += ["│ " + clean(line) for line in str(args.get("body", "")).splitlines()]
        lines.append(self._c("bold", "└" + "─" * 59))
        if msg.get("tainted"):
            lines.append("  ! This may have been influenced by untrusted content (an email or a web page).")
        self.out("\n".join(lines) + "\n")

    def approval(self, msg: dict[str, Any]) -> None:
        taint = (
            "\n  ! This may have been influenced by untrusted content (an email or a web page)."
            if msg.get("tainted")
            else ""
        )
        self.out(
            self._c(
                "warn",
                f"\n[approval needed: {clean(str(msg.get('summary')))} ({clean(str(msg.get('approval_id')))}). "
                f"Decide it in interactive kamu-chat or on your phone.]{taint}\n",
            )
        )

    def approval_closed(self, approval_id: str) -> None:
        pass

    def notice(self, text: str, style: str = "muted") -> None:
        self.out(self._c(style, text) + "\n")

    def lines(self, rows: list[tuple[str, str]]) -> None:
        for style, text in rows:
            self.out(self._c(style, text) + "\n")

    def new_conversation(self, clear: bool) -> None:
        self.out(self._c("muted", "(new conversation)\n"))


async def plain_repl(chat: Chat) -> None:
    """Line-by-line chat for when stdin or stdout is not a terminal."""
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str | None] = asyncio.Queue()

    def read_lines() -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line.rstrip("\n"))
        loop.call_soon_threadsafe(lines.put_nowait, None)

    def on_sigint() -> None:
        if chat.pending is not None:
            task = asyncio.ensure_future(chat.cancel())
            chat._bg.add(task)
            task.add_done_callback(chat._bg.discard)
        else:
            lines.put_nowait(None)

    with contextlib.suppress(NotImplementedError, RuntimeError):
        loop.add_signal_handler(signal.SIGINT, on_sigint)
    threading.Thread(target=read_lines, daemon=True).start()
    reader = asyncio.create_task(chat.reader())
    try:
        while not reader.done():
            get = asyncio.create_task(lines.get())
            await asyncio.wait({get, reader}, return_when=asyncio.FIRST_COMPLETED)
            if not get.done():
                get.cancel()
                break
            line = get.result()
            if line is None or not await chat.command(line.strip()):
                break
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader


async def amain(a: argparse.Namespace) -> int:
    path = default_socket(a.socket, a.config)
    try:
        client = await KamuClient.connect(path)
    except (FileNotFoundError, ConnectionRefusedError):
        print(f"kamu-chat: can't connect to {path}. Is the gateway running?", file=sys.stderr)
        return 1
    except PermissionError:
        print(f"kamu-chat: permission denied on {path}. Are you in the CLI group?", file=sys.stderr)
        return 1
    interactive = sys.stdin.isatty() and sys.stdout.isatty() and not a.plain
    try:
        if a.message:
            await one_shot(client, " ".join(a.message), color=sys.stdout.isatty() and not a.no_color)
        elif interactive:
            from kamu.cli.tui import run_tui

            await run_tui(client, path, color=not a.no_color)
        else:
            await plain_repl(Chat(client, PlainUI(color=False)))
    finally:
        await client.close()
    return 0


async def one_shot(client: KamuClient, text: str, color: bool) -> None:
    """Send one message; print the reply (as Markdown in a terminal)."""
    if not color:
        chat = Chat(client, PlainUI(color=False))
        reader = asyncio.create_task(chat.reader())
        await chat.send_message(text)
        reader.cancel()
        return

    class Buffered(PlainUI):
        def __init__(self) -> None:
            super().__init__(color=True)
            self.buf: list[str] = []

        def user(self, text: str) -> None:
            pass

        def token(self, text: str) -> None:
            self.buf.append(text)

        def tool(self, ev: dict[str, Any]) -> None:
            self.flush()
            if ev.get("phase") != "done":
                self.out(render.tool_line(str(ev.get("tool")), ev.get("args"), _width()) + "\n")

        def flush(self) -> None:
            if "".join(self.buf).strip():
                self.out(render.gutter(render.markdown("".join(self.buf), _width() - 2), "● ") + "\n")
            self.buf = []

        def reply_done(self, context: dict[str, Any] | None) -> None:
            self.flush()

        def draft(self, msg: dict[str, Any]) -> None:
            self.flush()
            self.out(render.draft_card(msg, _width()) + "\n")

    ui = Buffered()
    chat = Chat(client, ui)
    reader = asyncio.create_task(chat.reader())
    await chat.send_message(text)
    reader.cancel()


def _width() -> int:
    import shutil

    return shutil.get_terminal_size((100, 24)).columns


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="kamu-chat", description="Chat with Kamu from the terminal.")
    ap.add_argument("--socket", help="CLI socket path (default: from kamu.toml, or $KAMU_SOCKET)")
    ap.add_argument("--config", help="path to kamu.toml")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--plain", action="store_true", help="line-by-line chat without the interactive app")
    ap.add_argument("message", nargs="*", help="send one message and exit")
    a = ap.parse_args(argv)
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(asyncio.run(amain(a)))
