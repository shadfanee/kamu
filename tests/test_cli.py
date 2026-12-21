from __future__ import annotations

import asyncio
import contextlib
import io
from pathlib import Path

import pytest

from kamu.cli import ctl
from kamu.cli.chat import Chat, PlainUI
from kamu.cli.client import clean

from .conftest import EXAMPLES
from .harness import harness


def test_clean_strips_terminal_escapes() -> None:
    assert clean("ok\x1b[31mred\x1b[0m\x07\x1b]0;title\x07 done\nnext\t") == "okred done\nnext\t"
    assert clean("\x1b]52;c;ZXZpbA==\x1b\\x") == "x"  # OSC 52 clipboard write
    assert clean("a\x9b31mb") == "a31mb"  # C1 CSI


async def run_ctl(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()

    def go() -> int:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                ctl.main(argv)
            except SystemExit as e:
                if isinstance(e.code, str):
                    print(e.code)
                    return 1
                return int(e.code or 0)
        return 0

    code = await asyncio.to_thread(go)
    return code, buf.getvalue()


async def test_ctl_subcommands(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        s = ["--socket", str(h.rt.cli_socket)]
        code, out = await run_ctl([*s, "status"])
        assert code == 0 and "model:" in out and "server: mail" in out
        code, out = await run_ctl([*s, "stop"])
        assert code == 0 and "stopped" in out and h.gw.state.stopped
        code, out = await run_ctl([*s, "resume"])
        assert code == 0 and not h.gw.state.stopped
        code, out = await run_ctl([*s, "model", "load", "--timeout", "10"])
        assert code == 0 and "ready" in out
        code, out = await run_ctl([*s, "model", "unload", "--timeout", "10"])
        assert code == 0 and "asleep" in out
        code, out = await run_ctl([*s, "audit", "--today"])
        assert code == 0 and "stop" in out and "resume" in out and "chain head" in out


async def test_ctl_main_socket_cannot_resume(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        code, out = await run_ctl(["--socket", str(h.rt.main_socket), "resume"])
        assert code == 1 and "forbidden" in out


async def test_ctl_no_gateway(tmp_path: Path) -> None:
    code, out = await run_ctl(["--socket", str(tmp_path / "none.sock"), "status"])
    assert code != 0 and "Is the gateway running" in out


async def test_config_check_and_diff(tmp_path: Path) -> None:
    code, out = await run_ctl(
        [
            "--config",
            str(EXAMPLES / "kamu.example.toml"),
            "config",
            "check",
            "--policy",
            str(EXAMPLES / "policy.example.toml"),
        ]
    )
    assert code == 0 and "config OK" in out
    bad = tmp_path / "bad.toml"
    bad.write_text("[network]\nllama_swap_listen = '0.0.0.0:1'\n")
    code, out = await run_ctl(["--config", str(bad), "config", "check"])
    assert code == 2 and "loopback" in out
    code, out = await run_ctl(["--config", str(EXAMPLES / "kamu.example.toml"), "config", "diff"])
    assert code == 0 and "(rendered)" in out
    code, out = await run_ctl(
        ["--config", str(EXAMPLES / "kamu.example.toml"), "config", "render", str(tmp_path / "out")]
    )
    assert code == 0 and (tmp_path / "out/etc/kamu/nftables-kamu.nft").exists()


async def test_chat_prints_drafts_and_never_offers_approval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async with harness(tmp_path) as h:
        from kamu.cli.client import KamuClient

        client = await KamuClient.connect(str(h.rt.cli_socket))
        chat = Chat(client, PlainUI(color=False))
        reader = asyncio.create_task(chat.reader())
        await chat.send_message(
            '/tool kamu__draft_reply {"to": "a@example.com", "subject": "s", "body": "line1\\nline2"}'
        )
        await chat.send_message('/tool mail__set_flag {"message_id": "m1", "flag": "x"}')
        await chat.command("/status")
        await chat.command("/stop")
        for _ in range(100):
            if h.gw.state.stopped:
                break
            await asyncio.sleep(0.02)
        reader.cancel()
        await client.close()
        out = capsys.readouterr().out
        assert "DRAFT (not sent)" in out and "│ line2" in out
        assert "approval needed" in out and "Decide it in interactive kamu-chat or on your phone" in out
        assert "model:" in out
        assert h.gw.state.stopped
