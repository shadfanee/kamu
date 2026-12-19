"""kamu-chat: a streaming terminal chat with the gateway.

Commands: /status, /stop, /new, /quit (and /help). Drafts are printed clearly
labelled. Approval requests are shown, but they can't be approved here: only a
paired device can approve.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
import threading
import uuid
from typing import Any

from kamu.cli.client import KamuClient, clean, default_socket

DIM = "\033[2m"
BOLD = "\033[1m"
YEL = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
RST = "\033[0m"


def _c(code: str, text: str, color: bool) -> str:
    return f"{code}{text}{RST}" if color else text


class Chat:
    def __init__(self, client: KamuClient, color: bool) -> None:
        self.client = client
        self.color = color
        self.conversation = "cli-" + uuid.uuid4().hex[:12]
        self.mine: set[str] = set()
        self.pending: str | None = None
        self.done = asyncio.Event()
        self.done.set()
        self.waking_shown = False
        self.got_text = False
        self.last_status: dict[str, Any] = {}
        self._bg: asyncio.Future[None] | None = None

    def out(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    async def reader(self) -> None:
        while True:
            msg = await self.client.recv()
            if msg is None:
                self.out(_c(RED, "\n[gateway closed the connection]\n", self.color))
                self.done.set()
                return
            self.handle(msg)

    def handle(self, msg: dict[str, Any]) -> None:
        t = msg.get("type")
        mid = msg.get("message_id")
        if t == "status":
            self.last_status = msg
            if self.pending and msg.get("model") == "waking" and not self.waking_shown and not self.got_text:
                self.waking_shown = True
                self.out(_c(DIM, "waking the model…\n", self.color))
        elif t == "token" and mid == self.pending:
            self.got_text = True
            self.out(clean(str(msg.get("text", ""))).replace("\r", ""))
        elif t == "reasoning" and mid == self.pending:
            self.out(_c(DIM, clean(str(msg.get("text", ""))), self.color))
        elif t == "message_done" and mid == self.pending:
            self.out("\n")
            self.finish()
        elif t == "error":
            code = msg.get("code")
            detail = f" ({clean(str(msg['detail']))})" if msg.get("detail") else ""
            self.out(_c(RED, f"\n[error: {code}{detail}]\n", self.color))
            if mid == self.pending or mid is None:
                self.finish()
        elif t == "approval_request":
            # Act requests are broadcast to every client; show only this conversation's.
            if msg.get("conversation_id") == self.conversation:
                self.mine.add(str(msg.get("approval_id")))
                self.show_approval(msg)
        elif t == "notify" and (msg.get("ref_id") in self.mine or msg.get("kind") in ("stopped", "resumed")):
            self.out(
                _c(
                    DIM,
                    f"\n[{clean(str(msg.get('kind')))}{' ' + clean(str(msg['ref_id'])) if msg.get('ref_id') else ''}]\n",
                    self.color,
                )
            )

    def show_approval(self, msg: dict[str, Any]) -> None:
        action = msg.get("action") or {}
        args = action.get("arguments") or {}
        taint = (
            "\n  ! This may have been influenced by untrusted content (e.g. an email)." if msg.get("tainted") else ""
        )
        if msg.get("tier") == "draft":
            lines = [
                _c(BOLD + CYAN, "\n┌─ DRAFT (not sent) " + "─" * 40, self.color),
                f"│ To:      {clean(str(args.get('to', '')))}",
                f"│ Subject: {clean(str(args.get('subject', '')))}",
                "│",
            ]
            lines += ["│ " + clean(line) for line in str(args.get("body", "")).splitlines()]
            lines.append(_c(BOLD + CYAN, "└" + "─" * 59, self.color) + taint)
            self.out("\n".join(lines) + "\n")
        else:
            self.out(
                _c(
                    YEL,
                    f"\n[approval needed on your phone: {clean(str(msg.get('summary')))} "
                    f"({clean(str(msg.get('approval_id')))}). It can't be approved from the terminal.]{taint}\n",
                    self.color,
                )
            )

    def finish(self) -> None:
        self.pending = None
        self.done.set()

    def print_status(self) -> None:
        s = self.last_status
        tools = s.get("tools") or {}
        self.out(f"model: {s.get('model')}   tools: {'STOPPED' if tools.get('stopped') else 'on'}\n")
        for name, h in sorted((tools.get("servers") or {}).items()):
            self.out(f"  server {clean(name)}: {clean(str(h))}\n")
        for w in tools.get("warnings") or []:
            self.out(_c(YEL, f"  warning: {clean(str(w))}\n", self.color))

    async def send_message(self, text: str) -> None:
        self.pending = "m-" + uuid.uuid4().hex[:12]
        self.done.clear()
        self.waking_shown = False
        self.got_text = False
        await self.client.send(
            {
                "type": "user_message",
                "conversation_id": self.conversation,
                "message_id": self.pending,
                "device_id": "cli",
                "text": text,
            }
        )
        await self.done.wait()

    async def repl(self) -> None:
        loop = asyncio.get_running_loop()
        lines: asyncio.Queue[str | None] = asyncio.Queue()
        want_input = threading.Event()
        quit_ev = asyncio.Event()

        def read_lines() -> None:
            prompt = "you › " if sys.stdin.isatty() else ""
            while True:
                want_input.wait()
                want_input.clear()
                try:
                    line = input(prompt)
                except (EOFError, KeyboardInterrupt):
                    loop.call_soon_threadsafe(lines.put_nowait, None)
                    return
                loop.call_soon_threadsafe(lines.put_nowait, line)

        def on_sigint() -> None:
            if self.pending is not None:
                self._bg = asyncio.ensure_future(self.client.send({"type": "cancel", "message_id": self.pending}))
                self.out(_c(DIM, "\n[cancelling…]\n", self.color))
            else:
                self.out("\n")
                quit_ev.set()

        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal.SIGINT, on_sigint)
        threading.Thread(target=read_lines, daemon=True).start()
        reader = asyncio.create_task(self.reader())
        self.out(_c(DIM, "Kamu. /status /stop /new /quit. Ctrl-C cancels a reply.\n", self.color))
        try:
            while not reader.done() and not quit_ev.is_set():
                want_input.set()
                get = asyncio.create_task(lines.get())
                stop = asyncio.create_task(quit_ev.wait())
                await asyncio.wait({get, stop, reader}, return_when=asyncio.FIRST_COMPLETED)
                stop.cancel()
                if not get.done():
                    get.cancel()
                    break
                line = get.result()
                if line is None:
                    break
                if not await self.command(line.strip()):
                    break
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader

    async def command(self, line: str) -> bool:
        """Handle one input line. False means quit."""
        if not line:
            return True
        if line in ("/quit", "/exit"):
            return False
        if line == "/help":
            self.out(
                "/status  show model and tool status\n/stop    stop all tools now\n/new     start a new conversation\n/quit    leave\n"
            )
        elif line == "/status":
            await self.client.send({"type": "status_request"})
            await asyncio.sleep(0.2)
            self.print_status()
        elif line == "/stop":
            await self.client.send({"type": "stop", "device_id": "cli"})
            self.out(_c(YEL, "Stop sent: all tools are disabled until `kamu-ctl resume`.\n", self.color))
        elif line == "/new":
            self.conversation = "cli-" + uuid.uuid4().hex[:12]
            self.out(_c(DIM, "(new conversation)\n", self.color))
        elif line.startswith("/"):
            self.out("Unknown command. /help lists them. (Resume tools with `kamu-ctl resume`.)\n")
        else:
            self.out(_c(BOLD, "kamu › ", self.color))
            await self.send_message(line)
        return True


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
    chat = Chat(client, color=sys.stdout.isatty() and not a.no_color)
    if a.message:
        reader = asyncio.create_task(chat.reader())
        chat.out(_c(BOLD, "kamu › ", chat.color))
        await chat.send_message(" ".join(a.message))
        reader.cancel()
    else:
        await chat.repl()
    await client.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="kamu-chat", description="Chat with Kamu from the terminal.")
    ap.add_argument("--socket", help="CLI socket path (default: from kamu.toml, or $KAMU_SOCKET)")
    ap.add_argument("--config", help="path to kamu.toml")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("message", nargs="*", help="send one message and exit")
    a = ap.parse_args(argv)
    with contextlib.suppress(ImportError):
        import readline  # noqa: F401 - line editing for input()
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(asyncio.run(amain(a)))
