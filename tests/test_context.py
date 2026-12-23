"""/context: what the next request to the model carries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from kamu.cli.chat import Chat, PlainUI, context_rows
from kamu.cli.client import KamuClient
from kamu.protocol import messages as m

from .harness import ask, harness


async def _view(c: Any, *, full: bool = False, conv: str = "c1") -> dict[str, Any]:
    await c.send({"type": "context_request", "conversation_id": conv, "full": full})
    view: dict[str, Any] = await c.wait_for("context")
    return view


async def test_context_matches_what_the_model_gets(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        await c.send({"type": "memory", "op": "add", "text": "Prefers short answers."})
        await c.wait_for("memories")
        done = (await ask(c, "first thing", message="m1"))[-1]
        view = await _view(c, full=True)
        assert (view["used"], view["limit"]) == (done["context"]["used"], done["context"]["limit"])
        parts = {p["name"]: p for p in view["parts"]}
        assert parts["user"]["count"] == parts["assistant"]["count"] == 1

        await ask(c, "second thing", message="m2")
        sent = h.fm.requests[-1]
        prompt = sent["messages"][0]["content"]
        names = ("instructions", "notes", "date")
        assert prompt == "\n\n".join(parts[n]["text"] for n in names if n in parts) + "\n"
        assert "Prefers short answers." in parts["notes"]["text"]
        assert parts["tools"]["count"] == len(sent["tools"])
        assert [x["text"] for x in view["messages"]] == [x["content"] for x in sent["messages"][1:-1]]


async def test_context_sizes_only_and_other_conversations(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        await ask(c, "something secret", message="m1")
        view = await _view(c)
        assert "messages" not in view and not any("text" in p for p in view["parts"])
        assert "something secret" not in str(await _view(c, full=True, conv="other"))


async def test_context_counts_what_no_longer_fits(tmp_path: Path) -> None:
    extra = {"context": {"max_tokens": 3000, "compact": False}}
    async with harness(tmp_path, cfg_extra=extra) as h:
        c = await h.connect()
        for i in range(8):
            await ask(c, f"topic{i}\n/long 300", message=f"m{i}")
        view = await _view(c, full=True)
        assert view["left_out"] > 0 and view["left_out"] + len(view["messages"]) == 16
        assert view["used"] <= view["limit"]


async def test_context_fits_one_protocol_line(tmp_path: Path) -> None:
    extra = {"context": {"max_tokens": 1_000_000}, "model": {"context_window": 2_000_000}}
    async with harness(tmp_path, cfg_extra=extra) as h:
        c = await h.connect()
        for i in range(3):
            h.gw.state.append_exchange("c1", [{"role": "user", "content": f"{i}" + "x" * 500_000}])
        view = await _view(c, full=True)
        texts = [x["text"] for x in view["messages"]]
        assert texts[0].startswith("[too much") and texts[-1].startswith("2x")
        assert len(m.encode(m.ContextView(**view))) <= m.MAX_LINE_BYTES


async def test_context_is_cli_only(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        main = await h.connect("main")
        await main.send({"type": "context_request", "conversation_id": "c1"})
        assert (await main.wait_for("error"))["code"] == "forbidden"


def test_context_rows() -> None:
    msg = {
        "used": 4096,
        "limit": 32768,
        "left_out": 2,
        "parts": [
            {"name": "instructions", "tokens": 1000, "text": "Be kind."},
            {"name": "tools", "tokens": 9, "count": 3},
        ],
        "messages": [{"role": "tool", "text": "bad \x1b[2J text"}],
    }
    text = "\n".join(t for _, t in context_rows(msg))
    assert "4k of 32k tokens used (12%)" in text and "Tool descriptions (3)" in text
    assert "Be kind." in text and "2 older messages" in text
    assert "\x1b" not in text  # tool results can't drive the terminal
    del msg["messages"]
    assert "/context full" in context_rows(msg)[-1][1] and "Be kind." not in str(context_rows(msg))


async def test_context_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async with harness(tmp_path) as h:
        chat = Chat(await KamuClient.connect(str(h.rt.cli_socket)), PlainUI(color=False))
        reader = asyncio.create_task(chat.reader())
        try:
            await chat.command("hello there")
            for line, expected in (("/context", "/context full shows"), ("/context full", "── You ──\nhello there")):
                capsys.readouterr()
                await chat.command(line)
                out = ""
                async with asyncio.timeout(10):
                    while "tokens used" not in out or expected not in out:
                        await asyncio.sleep(0.02)
                        out += capsys.readouterr().out
        finally:
            reader.cancel()
