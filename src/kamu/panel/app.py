"""kamu-ctl's terminal control panel (Textual).

Talks to the gateway's CLI socket for live status, Stop/Resume and model
load/unload, and to the helper's admin socket for services, restarts, logs
and the firewall. It shows pending approvals but can never approve them:
approvals need a paired device's signature.

Every string that comes from the gateway, the helper or a log is shown as
plain text (no markup, control characters stripped).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime
from typing import Any, ClassVar

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Label, RichLog, Static, TabbedContent, TabPane

from kamu import __version__
from kamu.cli.client import KamuClient, clean, default_socket


def plain(s: Any) -> Text:
    return Text(clean(str(s)))


class Confirm(ModalScreen[bool]):
    DEFAULT_CSS = """
    Confirm { align: center middle; }
    #box { width: 64; height: auto; border: thick $warning; padding: 1 2; background: $surface; }
    #buttons { height: auto; margin-top: 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss(False)", "Cancel"), ("y", "dismiss(True)", "Yes")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Label(plain(self.question))
            with Horizontal(id="buttons"):
                yield Button("Yes (y)", id="yes", variant="warning")
                yield Button("Cancel (esc)", id="no")

    @on(Button.Pressed)
    def pressed(self, e: Button.Pressed) -> None:
        self.dismiss(e.button.id == "yes")


class Panel(App[int]):
    TITLE = "Kamu control panel"
    CSS = """
    #overview { padding: 1 2; }
    #summary { height: auto; }
    #warnings { color: $warning; height: auto; margin-top: 1; }
    #approvals { height: auto; margin-top: 1; }
    #hint { color: $text-muted; margin-top: 1; height: auto; }
    DataTable { height: 1fr; }
    #journal { height: 1fr; }
    #config { height: 1fr; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("s", "stop", "Stop tools"),
        Binding("r", "resume", "Resume"),
        Binding("l", "load", "Load model"),
        Binding("u", "unload", "Unload model"),
        Binding("R", "restart", "Restart unit"),
        Binding("j", "journal", "Logs"),
        Binding("f5", "refresh", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, socket: str, helper_socket: str | None, config: str | None) -> None:
        super().__init__()
        self.socket = socket
        self.helper_socket = helper_socket
        self.config_path = config
        self.client: KamuClient | None = None
        self.status: dict[str, Any] = {}
        self.approvals: dict[str, dict[str, Any]] = {}
        self.services: dict[str, Any] = {}
        self.journal_unit: str | None = None

    # ---- layout ----

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="tab-overview"):
            with TabPane("Overview", id="tab-overview"), Vertical(id="overview"):
                yield Static(id="summary", markup=False)
                yield Static(id="warnings", markup=False)
                yield Static(id="approvals", markup=False)
                yield Static(
                    "Approvals happen on your phone. They can't be approved here.",
                    id="hint",
                    markup=False,
                )
            with TabPane("Services", id="tab-services"):
                yield DataTable(id="units", cursor_type="row", zebra_stripes=True)
            with TabPane("Ports", id="tab-ports"):
                yield DataTable(id="ports", cursor_type="row", zebra_stripes=True)
            with TabPane("Logs", id="tab-logs"):
                yield RichLog(id="journal", wrap=False, markup=False, highlight=False, max_lines=5000)
            with TabPane("Audit", id="tab-audit"):
                yield DataTable(id="audit", cursor_type="row", zebra_stripes=True)
            with TabPane("Config", id="tab-config"):
                yield RichLog(id="config", wrap=False, markup=False, highlight=False)
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = f"kamu {__version__}"
        self.query_one("#units", DataTable).add_columns("unit", "state", "memory", "restarts", "since")
        self.query_one("#ports", DataTable).add_columns("port", "what", "listening on", "owner", "note")
        self.query_one("#audit", DataTable).add_columns("time", "event", "details")
        self.render_overview()
        self.connect_gateway()
        self.refresh_services()
        self.refresh_config()
        self.set_interval(10, self.refresh_services)

    # ---- gateway ----

    @work(exclusive=True, group="gateway")
    async def connect_gateway(self) -> None:
        while True:
            try:
                self.client = await KamuClient.connect(self.socket)
            except (OSError, ConnectionError) as e:
                self.client = None
                self.status = {"model": "unreachable", "error": f"can't reach the gateway at {self.socket}: {e}"}
                self.render_overview()
                await asyncio.sleep(3)
                continue
            self.status.pop("error", None)
            await self.client.send({"type": "audit_request", "limit": 200})
            try:
                while True:
                    msg = await self.client.recv()
                    if msg is None:
                        break
                    self.on_gateway(msg)
            except (OSError, ConnectionError, ValueError):
                pass
            self.client = None
            self.status = {"model": "unreachable", "error": "the gateway closed the connection"}
            self.render_overview()
            await asyncio.sleep(1)

    def on_gateway(self, msg: dict[str, Any]) -> None:
        t = msg.get("type")
        if t == "status":
            self.status = msg
            self.render_overview()
        elif t == "approval_request":
            self.approvals[str(msg.get("approval_id"))] = msg
            self.render_overview()
        elif t == "notify":
            ref = str(msg.get("ref_id"))
            if ref in self.approvals and msg.get("kind") in (
                "action_done",
                "action_denied",
                "action_failed",
                "expired",
            ):
                self.approvals.pop(ref, None)
                self.render_overview()
            self.notify(clean(f"{msg.get('kind')}: {msg.get('ref_id') or ''}"), timeout=4)
        elif t == "audit":
            self.render_audit(msg.get("events") or [])
        elif t == "error":
            self.notify(clean(f"gateway: {msg.get('code')} {msg.get('detail') or ''}"), severity="error")

    async def send(self, msg: dict[str, Any]) -> bool:
        if self.client is None:
            self.notify("not connected to the gateway", severity="error")
            return False
        await self.client.send(msg)
        return True

    def render_overview(self) -> None:
        s = self.status
        tools = s.get("tools") or {}
        lines = [
            f"Model:  {s.get('model', 'connecting…')}",
            f"Tools:  {'STOPPED  (press r to resume)' if tools.get('stopped') else 'on'}",
        ]
        if s.get("error"):
            lines.append(str(s["error"]))
        for name, state in sorted((tools.get("servers") or {}).items()):
            lines.append(f"Server: {name}  {state}")
        for k, v in sorted(s.items()):
            if k not in ("type", "model", "tools", "error") and isinstance(v, dict):
                n = len(v["summary"]) if isinstance(v.get("summary"), list) else None
                lines.append(f"Status: {k}  {v.get('state')}" + (f" ({n} items)" if n is not None else ""))
        for g in self.services.get("gpu") or []:
            used, total = g.get("vram_used_bytes", 0) / 2**30, g.get("vram_total_bytes", 0) / 2**30
            lines.append(f"VRAM:   {used:.1f} / {total:.1f} GiB ({g.get('card')})")
        self.query_one("#summary", Static).update(plain("\n".join(lines)))
        warnings = [str(w) for w in tools.get("warnings") or []]
        for p in self.services.get("ports") or []:
            if p.get("exposed"):
                warnings.append(f"port {p['port']} ({p.get('label')}) listens beyond loopback")
        self.query_one("#warnings", Static).update(plain("\n".join(f"⚠ {w}" for w in warnings)))
        pend = [
            f"• {a.get('tier')}: {(a.get('action') or {}).get('tool')}  ({a.get('approval_id')})"
            + ("  [tainted]" if a.get("tainted") else "")
            for a in self.approvals.values()
            if a.get("tier") == "act"
        ]
        self.query_one("#approvals", Static).update(
            plain("Waiting for approval on your phone:\n" + "\n".join(pend) if pend else "")
        )

    def render_audit(self, events: list[dict[str, Any]]) -> None:
        table = self.query_one("#audit", DataTable)
        table.clear()
        for e in reversed(events):
            ts = datetime.fromtimestamp(e.get("ts", 0)).strftime("%m-%d %H:%M:%S")
            details = "  ".join(f"{k}={v}" for k, v in e.items() if k not in ("ts", "event", "seq", "hash", "prev"))
            table.add_row(plain(ts), plain(e.get("event")), plain(details[:200]))

    # ---- helper ----

    async def helper(self, verb: str, **args: Any) -> Any:
        from kamu.helper.client import HelperFailed, HelperUnavailable, helper_request

        if not self.helper_socket:
            raise HelperUnavailable("no helper socket configured")
        try:
            return await helper_request(self.helper_socket, verb, **args)
        except HelperFailed as e:
            self.notify(clean(e.render()), severity="error", timeout=10)
            raise

    @work(exclusive=True, group="services")
    async def refresh_services(self) -> None:
        from kamu.helper.client import HelperFailed, HelperUnavailable

        try:
            st = await self.helper("status")
        except (HelperUnavailable, HelperFailed):
            st = await asyncio.to_thread(self._local_probe)
        self.services = st or {}
        units = self.query_one("#units", DataTable)
        keep = units.cursor_row
        units.clear()
        for u in self.services.get("services") or []:
            state = "not installed" if u.get("load") == "not-found" else f"{u.get('state')}/{u.get('sub')}"
            mem = f"{u['memory_bytes'] / 2**20:.0f} MiB" if u.get("memory_bytes") else ""
            units.add_row(
                plain(u.get("unit")),
                plain(state),
                plain(mem),
                plain(u.get("restarts") or ""),
                plain(u.get("since") or ""),
                key=str(u.get("unit")),
            )
        for c in self.services.get("containers") or []:
            health = f" ({c['health']})" if c.get("health") else ""
            units.add_row(plain(f"container {c.get('label')}"), plain(f"{c.get('state')}{health}"), "", "", "")
        with contextlib.suppress(Exception):
            units.move_cursor(row=keep)
        ports = self.query_one("#ports", DataTable)
        ports.clear()
        for p in self.services.get("ports") or []:
            note = []
            if p.get("exposed"):
                note.append("EXPOSED beyond loopback")
            if p.get("unexpected_owner"):
                note.append("unexpected owner")
            ports.add_row(
                plain(p.get("port")),
                plain(p.get("label")),
                plain(", ".join(p.get("addresses") or []) or "not listening"),
                plain(", ".join(p.get("users") or [])),
                plain("; ".join(note)),
            )
        self.render_overview()

    def _local_probe(self) -> dict[str, Any]:
        from kamu.config.load import ConfigError, load_config
        from kamu.system import probe

        try:
            cfg = load_config(self.config_path)
        except ConfigError:
            return {}
        return probe.system_probe(cfg)

    @work(exclusive=True, group="config")
    async def refresh_config(self) -> None:
        from kamu.config.load import ConfigError, check_policy_against_config, load_config, load_policy
        from kamu.render import diff_bundle, render_bundle

        log = self.query_one("#config", RichLog)
        log.clear()
        try:
            cfg = load_config(self.config_path)
        except ConfigError as e:
            log.write(plain(e.render()))
            return
        log.write(plain(f"kamu.toml: {cfg.paths.config_file} — valid"))
        try:
            problems = check_policy_against_config(cfg, load_policy(cfg.paths.policy))
            log.write(plain("policy: " + ("OK" if not problems else "; ".join(problems))))
        except ConfigError as e:
            log.write(plain(e.render()))
        diff = await asyncio.to_thread(lambda: diff_bundle(render_bundle(cfg)))
        log.write(
            plain(
                "\nGenerated files match kamu.toml."
                if not diff
                else "\nPending changes (apply with kamu-ctl config apply):"
            )
        )
        if diff:
            log.write(plain(diff))

    # ---- actions ----

    def action_refresh(self) -> None:
        self.refresh_services()
        self.refresh_config()
        if self.client is not None:
            self.run_worker(self.send({"type": "audit_request", "limit": 200}), group="send")

    async def action_stop(self) -> None:
        # Stop is never behind a confirmation: it must be one key.
        if await self.send({"type": "stop", "device_id": "panel"}):
            self.notify("All tools stopped.", severity="warning")

    def action_resume(self) -> None:
        def done(yes: bool | None) -> None:
            if yes:
                self.run_worker(self.send({"type": "resume"}), group="send")

        self.push_screen(Confirm("Turn tools back on?"), done)

    async def action_load(self) -> None:
        await self.send({"type": "model_load", "device_id": "panel"})

    async def action_unload(self) -> None:
        await self.send({"type": "model_unload", "device_id": "panel"})

    def _selected_unit(self) -> str | None:
        table = self.query_one("#units", DataTable)
        if table.row_count == 0:
            return None
        with contextlib.suppress(Exception):
            key = table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value
            if key and not key.startswith("container"):
                return str(key)
        return None

    def action_restart(self) -> None:
        unit = self._selected_unit()
        if unit is None:
            self.notify("Pick a unit on the Services tab first.")
            return

        def done(yes: bool | None) -> None:
            if yes:
                self.do_restart(unit)

        self.push_screen(Confirm(f"Restart {unit}?"), done)

    @work(group="helper")
    async def do_restart(self, unit: str) -> None:
        from kamu.helper.client import HelperFailed, HelperUnavailable

        try:
            await self.helper("restart", unit=unit)
        except HelperUnavailable as e:
            self.notify(clean(str(e)), severity="error")
            return
        except HelperFailed:
            return
        self.notify(f"Restarted {unit}.")
        self.refresh_services()

    def action_journal(self) -> None:
        unit = self._selected_unit() or self.journal_unit
        if unit is None:
            self.notify("Pick a unit on the Services tab first.")
            return
        self.journal_unit = unit
        self.show_journal(unit)

    @work(exclusive=True, group="journal")
    async def show_journal(self, unit: str) -> None:
        from kamu.helper.client import HelperFailed, HelperUnavailable

        log = self.query_one("#journal", RichLog)
        log.clear()
        self.query_one(TabbedContent).active = "tab-logs"
        try:
            r = await self.helper("journal", unit=unit, lines=300)
        except HelperUnavailable as e:
            log.write(plain(str(e)))
            return
        except HelperFailed:
            return
        log.write(plain(f"── {unit} ──"))
        for line in str(r.get("text", "")).splitlines():
            log.write(plain(line))

    async def on_unmount(self) -> None:
        if self.client is not None:
            await self.client.close()


def run_panel(a: argparse.Namespace) -> int:
    from kamu.cli.ctl import helper_socket

    app = Panel(default_socket(a.socket, a.config), helper_socket(a), a.config)
    return app.run() or 0
