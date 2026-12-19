"""kamu-ctl: the control panel (TUI with no arguments) and scriptable subcommands."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from typing import Any

from kamu import __version__
from kamu.cli.client import KamuClient, clean, default_socket

# ---- gateway subcommands ------------------------------------------------------


async def _with_client(a: argparse.Namespace) -> KamuClient:
    path = default_socket(a.socket, a.config)
    try:
        return await KamuClient.connect(path)
    except (FileNotFoundError, ConnectionRefusedError):
        raise SystemExit(f"kamu-ctl: can't connect to {path}. Is the gateway running?") from None
    except PermissionError:
        raise SystemExit(f"kamu-ctl: permission denied on {path}. Are you in the CLI group?") from None


async def cmd_status(a: argparse.Namespace) -> int:
    c = await _with_client(a)
    try:
        s = await c.wait_for("status", timeout=10)
    finally:
        await c.close()
    if a.json:
        print(json.dumps(s, indent=2))
    else:
        print(format_status(s))
    return 0


def format_status(s: dict[str, Any]) -> str:
    tools = s.get("tools") or {}
    lines = [
        f"model:  {s.get('model')}",
        f"tools:  {'STOPPED (kamu-ctl resume to re-enable)' if tools.get('stopped') else 'on'}",
    ]
    for name, h in sorted((tools.get("servers") or {}).items()):
        lines.append(f"server: {clean(name)} {clean(str(h))}")
    for name, h in sorted((tools.get("health") or {}).items()):
        lines.append(f"  tool {clean(name)}: {clean(str(h))}")
    for w in tools.get("warnings") or []:
        lines.append(f"WARNING: {clean(str(w))}")
    for k, v in s.items():
        if k not in ("type", "model", "tools") and isinstance(v, dict):
            lines.append(f"{clean(k)}: {clean(str(v.get('state')))}")
    return "\n".join(lines)


async def cmd_simple(a: argparse.Namespace, msg: dict[str, Any], expect: str) -> int:
    c = await _with_client(a)
    try:
        await c.wait_for("status", timeout=10)  # greeting
        await c.send(msg)
        reply = await c.wait_for(expect, "error", timeout=a.timeout)
    finally:
        await c.close()
    if reply.get("type") == "error":
        print(f"kamu-ctl: {reply.get('code')} {clean(str(reply.get('detail') or ''))}".rstrip(), file=sys.stderr)
        return 1
    return 0


async def cmd_stop(a: argparse.Namespace) -> int:
    rc = await cmd_simple(a, {"type": "stop", "device_id": "cli"}, "notify")
    if rc == 0:
        print("All tools stopped. They stay off (also across restarts) until `kamu-ctl resume`.")
    return rc


async def cmd_resume(a: argparse.Namespace) -> int:
    rc = await cmd_simple(a, {"type": "resume"}, "notify")
    if rc == 0:
        print("Tools resumed.")
    return rc


async def cmd_model(a: argparse.Namespace) -> int:
    c = await _with_client(a)
    try:
        await c.wait_for("status", timeout=10)
        await c.send({"type": f"model_{a.action}", "device_id": "cli"})
        want = "ready" if a.action == "load" else "asleep"
        deadline = time.monotonic() + a.timeout
        while time.monotonic() < deadline:
            msg = await c.wait_for("status", "error", timeout=deadline - time.monotonic())
            if msg.get("type") == "error":
                print(f"kamu-ctl: {msg.get('code')}", file=sys.stderr)
                return 1
            print(f"model: {msg.get('model')}")
            if msg.get("model") == want:
                return 0
    except TimeoutError:
        print("kamu-ctl: timed out waiting for the model", file=sys.stderr)
        return 1
    finally:
        await c.close()
    return 1


async def cmd_audit(a: argparse.Namespace) -> int:
    since = None
    if a.today:
        since = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    c = await _with_client(a)
    try:
        await c.wait_for("status", timeout=10)
        await c.send(
            {"type": "audit_request", "since": int(since) if since else None, "limit": a.limit}
            if since
            else {"type": "audit_request", "limit": a.limit}
        )
        reply = await c.wait_for("audit", "error", timeout=10)
    finally:
        await c.close()
    if reply.get("type") == "error":
        print(f"kamu-ctl: {reply.get('code')}", file=sys.stderr)
        return 1
    events = reply.get("events") or []
    if a.json:
        print(json.dumps(reply, indent=2))
        return 0
    print(format_audit(events))
    print(f"chain head: {reply.get('head', '')[:16]}…  ({len(events)} events)")
    return 0


def format_audit(events: list[dict[str, Any]]) -> str:
    lines = []
    for e in events:
        ts = datetime.fromtimestamp(float(e.get("ts", 0))).strftime("%H:%M:%S")
        parts = [ts, f"{clean(str(e.get('event'))):<18}"]
        for k in (
            "tool",
            "tier",
            "decision",
            "outcome",
            "reason",
            "approval_id",
            "device_id",
            "socket",
            "duration_ms",
            "detail",
        ):
            if k in e:
                v = e[k]
                parts.append(f"{k}={clean(str(v))[:60]}" if k != "duration_ms" else f"{v}ms")
        lines.append("  ".join(parts))
    return "\n".join(lines)


# ---- config subcommands -----------------------------------------------------------


def cmd_config_check(a: argparse.Namespace) -> int:
    from kamu.config.load import ConfigError, check_host, check_policy_against_config, load_config, load_policy

    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(e.render(), file=sys.stderr)
        return 2
    ok = True
    policy_path = a.policy or cfg.paths.policy
    try:
        policy = load_policy(policy_path)
        for p in check_policy_against_config(cfg, policy):
            print(f"policy: {p}", file=sys.stderr)
            ok = False
    except ConfigError as e:
        print(e.render(), file=sys.stderr)
        ok = False
    if a.host:
        r = check_host(cfg)
        for w in r.warnings:
            print(f"warning: {w}")
        for err in r.errors:
            print(f"error: {err}", file=sys.stderr)
        ok = ok and r.ok
    print("config OK" if ok else "config has problems")
    return 0 if ok else 1


def cmd_config_diff(a: argparse.Namespace) -> int:
    from kamu.config.load import ConfigError, load_config
    from kamu.render import diff_bundle, render_bundle

    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(e.render(), file=sys.stderr)
        return 2
    d = diff_bundle(render_bundle(cfg, a.templates))
    print(d if d else "No changes: every generated file matches kamu.toml.")
    return 0


def cmd_config_render(a: argparse.Namespace) -> int:
    """Write the generated files under a directory, mirroring their paths (for review)."""
    from pathlib import Path

    from kamu.config.load import ConfigError, load_config
    from kamu.render import render_bundle

    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(e.render(), file=sys.stderr)
        return 2
    out = Path(a.out)
    for f in render_bundle(cfg, a.templates):
        target = out / f.path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f.content)
        print(target)
    return 0


# ---- main ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="kamu-ctl", description="Kamu control panel. With no command, opens the terminal UI."
    )
    ap.add_argument("--config", help="path to kamu.toml (default: $KAMU_CONFIG or /etc/kamu/kamu.toml)")
    ap.add_argument("--socket", help="gateway CLI socket (default: from kamu.toml)")
    ap.add_argument("--version", action="version", version=f"kamu {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("status", help="show model and tool status")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("stop", help="stop all tools now (persists until resume)")
    p.add_argument("--timeout", type=float, default=10)
    p = sub.add_parser("resume", help="turn tools back on (CLI socket only)")
    p.add_argument("--timeout", type=float, default=10)
    p = sub.add_parser("model", help="load (warm up) or unload the model now")
    p.add_argument("action", choices=["load", "unload"])
    p.add_argument("--timeout", type=float, default=900)
    p = sub.add_parser("audit", help="show audit log events")
    p.add_argument("--today", action="store_true")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true")

    cfgp = sub.add_parser("config", help="check, diff or render kamu.toml")
    csub = cfgp.add_subparsers(dest="config_cmd", required=True)
    p = csub.add_parser("check", help="validate kamu.toml and the policy")
    p.add_argument("--policy", help="policy file (default: paths.policy from kamu.toml)")
    p.add_argument(
        "--host", action="store_true", help="also check users, groups, files and llama-server flags on this machine"
    )
    p = csub.add_parser("diff", help="show what apply would change in every generated file")
    p.add_argument("--templates", help="template override directory")
    p = csub.add_parser("render", help="write generated files under a directory for review")
    p.add_argument("out")
    p.add_argument("--templates", help="template override directory")
    return ap


def main(argv: list[str] | None = None) -> None:
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.cmd is None:
        from kamu.panel.app import run_panel

        sys.exit(run_panel(a))
    if a.cmd == "config":
        fn = {"check": cmd_config_check, "diff": cmd_config_diff, "render": cmd_config_render}[a.config_cmd]
        sys.exit(fn(a))
    coro = {"status": cmd_status, "stop": cmd_stop, "resume": cmd_resume, "model": cmd_model, "audit": cmd_audit}[a.cmd]
    try:
        sys.exit(asyncio.run(coro(a)))
    except KeyboardInterrupt:
        sys.exit(130)
