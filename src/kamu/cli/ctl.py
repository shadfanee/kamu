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


async def cmd_memory(a: argparse.Namespace) -> int:
    req: dict[str, Any] = {"type": "memory", "op": a.op}
    if a.op == "add":
        if not a.text:
            print("kamu-ctl: memory add needs the note's text", file=sys.stderr)
            return 2
        req.update(text=" ".join(a.text), private=a.private)
    elif a.op in ("forget", "private", "public"):
        if len(a.text) != 1 or not (a.text[0].isascii() and a.text[0].isdigit()):
            print(f"kamu-ctl: memory {a.op} needs one note number", file=sys.stderr)
            return 2
        req["id"] = int(a.text[0])
    c = await _with_client(a)
    try:
        await c.wait_for("status", timeout=10)
        await c.send(req)
        reply = await c.wait_for("memories", "error", timeout=10)
    finally:
        await c.close()
    if reply.get("type") == "error":
        print(f"kamu-ctl: {reply.get('code')} {clean(str(reply.get('detail') or ''))}".rstrip(), file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(reply, indent=2))
        return 0
    from kamu.cli.chat import memory_rows

    for _, line in memory_rows(reply):
        print(line)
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


# ---- helper subcommands (privileged actions, admin group) ---------------------------


def helper_socket(a: argparse.Namespace) -> str:
    if a.helper_socket:
        return str(a.helper_socket)
    from kamu.config.load import ConfigError, load_config

    try:
        return load_config(a.config).helper.admin_socket
    except ConfigError:
        from kamu.config.schema import Helper

        return Helper().admin_socket


async def _helper(a: argparse.Namespace, verb: str, **args: Any) -> Any:
    from kamu.helper.client import HelperFailed, HelperUnavailable, helper_request

    try:
        return await helper_request(helper_socket(a), verb, **args)
    except HelperUnavailable as e:
        raise SystemExit(f"kamu-ctl: {e}") from None
    except HelperFailed as e:
        raise SystemExit(clean(e.render())) from None


def _size(n: Any) -> str:
    if not isinstance(n, int):
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def format_services(st: dict[str, Any]) -> str:
    lines = ["SERVICES"]
    for u in st.get("services", []):
        extra = []
        if u.get("memory_bytes"):
            extra.append(_size(u["memory_bytes"]))
        if u.get("restarts"):
            extra.append(f"{u['restarts']} restarts")
        state = f"{u.get('state')}/{u.get('sub')}" if u.get("sub") else str(u.get("state"))
        if u.get("load") == "not-found":
            state = "not installed"
        lines.append(f"  {clean(str(u.get('unit'))):32} {clean(state):22} {clean(', '.join(extra))}")
    if st.get("containers"):
        lines.append("CONTAINERS")
        for c in st["containers"]:
            health = f" ({c['health']})" if c.get("health") else ""
            lines.append(f"  {clean(str(c.get('label'))):32} {clean(str(c.get('state')))}{clean(health)}")
    if st.get("ports"):
        lines.append("PORTS")
        for p in st["ports"]:
            if p.get("listening"):
                who = ", ".join(p.get("users") or [])
                where = ", ".join(p.get("addresses") or [])
                flag = "  EXPOSED beyond loopback!" if p.get("exposed") else ""
                flag += "  unexpected owner" if p.get("unexpected_owner") else ""
                lines.append(f"  {p['port']:<6} {clean(str(p.get('label'))):28} {clean(where)} ({clean(who)}){flag}")
            else:
                lines.append(f"  {p['port']:<6} {clean(str(p.get('label'))):28} not listening")
    for g in st.get("gpu", []):
        lines.append(
            f"GPU {g['card']}: VRAM {_size(g['vram_used_bytes'])} / {_size(g['vram_total_bytes'])}"
            + (f", busy {g['busy_percent']}%" if g.get("busy_percent") is not None else "")
        )
    return "\n".join(lines)


async def cmd_services(a: argparse.Namespace) -> int:
    from kamu.helper.client import HelperUnavailable, helper_request

    try:
        st = await helper_request(helper_socket(a), "status")
    except HelperUnavailable:
        # Without the helper: everything but container states.
        from kamu.config.load import load_config
        from kamu.system import probe

        cfg = load_config(a.config)
        st = await asyncio.to_thread(probe.system_probe, cfg)
    print(json.dumps(st, indent=2) if a.json else format_services(st))
    return 0


async def cmd_restart(a: argparse.Namespace) -> int:
    await _helper(a, "restart", unit=a.unit)
    print(f"restarted {a.unit}")
    return 0


async def cmd_journal(a: argparse.Namespace) -> int:
    r = await _helper(a, "journal", unit=a.unit, lines=a.lines)
    print(clean(r["text"]), end="")
    return 0


async def cmd_users(a: argparse.Namespace) -> int:
    r = await _helper(a, "user-check")
    for row in r["users"]:
        if "group" in row:
            members = ", ".join(row.get("members", [])) if row.get("exists") else "MISSING"
            lines = f"group {row['group']}: {members or '(no members)'}"
        elif not row.get("exists"):
            lines = f"user {row['user']} ({row['role']}): MISSING"
        else:
            lines = f"user {row['user']} ({row['role']}): uid {row['uid']}, groups {', '.join(row['groups'])}"
        print(clean(lines))
    for w in r["warnings"]:
        print(f"warning: {clean(w)}")
    for e in r["errors"]:
        print(f"error: {clean(e)}")
    return 1 if r["errors"] else 0


async def cmd_firewall(a: argparse.Namespace) -> int:
    await _helper(a, "firewall-reload")
    print("firewall rules checked and reloaded")
    return 0


async def cmd_apply(a: argparse.Namespace, kind: str) -> int:
    """Show what would change, ask, then apply through the helper (which can roll back)."""
    import hashlib
    from pathlib import Path

    text = await asyncio.to_thread(Path(a.file).read_text, encoding="utf-8")
    plan = await _helper(a, f"{kind}-check", toml=text)
    if not plan["changed"]:
        print("No changes.")
        return 0
    print(clean(plan["diff"]))
    print(f"Files: {len(plan['changed'])}. Restarts: {', '.join(plan['restart']) or 'none'}.")
    if not a.yes:
        answer = await asyncio.to_thread(input, "Apply these changes? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Not applied.")
            return 1
    r = await _helper(
        a, f"{kind}-apply", toml=text, expect_diff_sha256=hashlib.sha256(plan["diff"].encode()).hexdigest()
    )
    print(f"Applied. Restarted: {', '.join(r['restarted']) or 'nothing'}.")
    return 0


async def cmd_config_apply(a: argparse.Namespace) -> int:
    return await cmd_apply(a, "config")


async def cmd_policy_apply(a: argparse.Namespace) -> int:
    return await cmd_apply(a, "policy")


# ---- main ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="kamu-ctl", description="Kamu control panel. With no command, opens the terminal UI."
    )
    ap.add_argument("--config", help="path to kamu.toml (default: $KAMU_CONFIG or /etc/kamu/kamu.toml)")
    ap.add_argument("--socket", help="gateway CLI socket (default: from kamu.toml)")
    ap.add_argument("--helper-socket", help="helper admin socket (default: from kamu.toml)")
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

    p = sub.add_parser("memory", help="list, add or forget the notes Kamu keeps about you")
    p.add_argument("op", nargs="?", default="list", choices=["list", "add", "forget", "private", "public"])
    p.add_argument("text", nargs="*", help="add: the note; forget/private/public: its number")
    p.add_argument("--private", action="store_true", help="add: keep it out of the prompt")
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
    p = csub.add_parser("apply", help="install a new kamu.toml through the helper (shows the diff first)")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true", help="don't ask")

    polp = sub.add_parser("policy", help="install a new tool policy through the helper")
    psub = polp.add_subparsers(dest="policy_cmd", required=True)
    p = psub.add_parser("apply", help="check, show the diff, then install and restart the gateway")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true", help="don't ask")

    p = sub.add_parser("services", help="units, containers, ports and VRAM")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("restart", help="restart one of services.restartable (helper)")
    p.add_argument("unit")
    p = sub.add_parser("journal", help="recent log lines of one of kamu's units (helper)")
    p.add_argument("unit")
    p.add_argument("-n", "--lines", type=int, default=100)
    sub.add_parser("users", help="check service users and groups (helper)")
    fw = sub.add_parser("firewall", help="check and reload the nftables rules (helper)")
    fw.add_argument("action", choices=["reload"])
    return ap


def main(argv: list[str] | None = None) -> None:
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.cmd is None:
        from kamu.panel.app import run_panel

        sys.exit(run_panel(a))
    if a.cmd == "config" and a.config_cmd != "apply":
        fn = {"check": cmd_config_check, "diff": cmd_config_diff, "render": cmd_config_render}[a.config_cmd]
        sys.exit(fn(a))
    coros = {
        "status": cmd_status,
        "stop": cmd_stop,
        "resume": cmd_resume,
        "model": cmd_model,
        "audit": cmd_audit,
        "memory": cmd_memory,
        "services": cmd_services,
        "restart": cmd_restart,
        "journal": cmd_journal,
        "users": cmd_users,
        "firewall": cmd_firewall,
        "config": cmd_config_apply,
        "policy": cmd_policy_apply,
    }
    try:
        sys.exit(asyncio.run(coros[a.cmd](a)))
    except KeyboardInterrupt:
        sys.exit(130)
