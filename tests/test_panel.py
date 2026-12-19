from __future__ import annotations

import asyncio
from pathlib import Path

from textual.widgets import DataTable, Static

from kamu.panel.app import Panel

from .harness import ask, harness


def text(app: Panel, wid: str) -> str:
    return str(app.query_one(wid, Static).render())


async def wait_for(cond, timeout: float = 10) -> None:  # type: ignore[no-untyped-def]
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.05)


async def test_panel_live_status_stop_resume(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        app = Panel(str(h.rt.cli_socket), None, str(tmp_path / "missing.toml"))
        async with app.run_test() as pilot:
            await wait_for(lambda: "Model:  asleep" in text(app, "#summary"))
            await pilot.press("s")
            await wait_for(lambda: h.gw.state.stopped)
            await wait_for(lambda: "STOPPED" in text(app, "#summary"))
            await pilot.press("r")  # asks first
            await pilot.press("y")
            await wait_for(lambda: not h.gw.state.stopped)
            await pilot.press("l")
            await wait_for(lambda: "Model:  ready" in text(app, "#summary"))
            assert app.query_one("#audit", DataTable).row_count > 0


async def test_panel_shows_pending_act_but_cannot_approve(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        app = Panel(str(h.rt.cli_socket), None, None)
        async with app.run_test() as pilot:
            await wait_for(lambda: app.client is not None)
            c = await h.connect()
            await ask(c, '/tool mail__set_flag {"message_id": "m1", "flag": "x"}')
            await wait_for(lambda: "mail.set_flag" in text(app, "#approvals"))
            for key in ("y", "enter", "a"):
                await pilot.press(key)
            await asyncio.sleep(0.2)
            assert h.mcp.flags == []
            assert "can't be approved here" in text(app, "#hint")


async def test_panel_survives_gateway_down(tmp_path: Path) -> None:
    app = Panel(str(tmp_path / "none.sock"), None, None)
    async with app.run_test():
        await wait_for(lambda: "can't reach the gateway" in text(app, "#summary"))
