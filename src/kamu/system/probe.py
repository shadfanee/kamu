"""Read-only probes of the machine: units, listening ports, users, GPU memory.

Everything here works without root. The gateway uses it for the `system`
message, kamu-ctl and the control panel for their status views, and the
helper adds container states (which need the container engine's socket).
"""

from __future__ import annotations

import contextlib
import grp
import platform
import pwd
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kamu.config.schema import KamuConfig, parse_hostport

# Groups that make a service user root-equivalent or able to read every log.
PRIVILEGED_GROUPS = frozenset({"sudo", "wheel", "admin", "root", "docker", "lxd", "libvirt", "disk", "adm", "shadow"})

UNIT_PROPS = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "MemoryCurrent",
    "NRestarts",
    "ActiveEnterTimestamp",
)

Runner = Callable[[list[str], float], tuple[int, str]]


def run(argv: list[str], timeout: float = 10) -> tuple[int, str]:
    """Run a fixed argv (never a shell). Returns (exit code, stdout)."""
    try:
        p = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__
    return p.returncode, p.stdout


def unit_states(cfg: KamuConfig, units: list[str] | None = None, runner: Runner = run) -> list[dict[str, Any]]:
    units = units or [*cfg.all_units, *cfg.services.watch]
    code, out = runner([cfg.helper.systemctl, "show", "--no-pager", "-p", ",".join(UNIT_PROPS), "--", *units], 10)
    if code != 0 and not out:
        return [{"unit": u, "state": "unknown"} for u in units]
    blocks = [b for b in out.strip().split("\n\n") if b.strip()]
    states: dict[str, dict[str, Any]] = {}
    for b in blocks:
        kv = dict(line.split("=", 1) for line in b.splitlines() if "=" in line)
        uid = kv.get("Id", "")
        if not uid:
            continue
        mem = kv.get("MemoryCurrent", "")
        states[uid] = {
            "unit": uid,
            "load": kv.get("LoadState"),
            "state": kv.get("ActiveState"),
            "sub": kv.get("SubState"),
            "pid": int(kv["MainPID"]) if kv.get("MainPID", "").isdigit() and kv["MainPID"] != "0" else None,
            "memory_bytes": int(mem) if mem.isdigit() else None,
            "restarts": int(kv["NRestarts"]) if kv.get("NRestarts", "").isdigit() else None,
            "since": kv.get("ActiveEnterTimestamp") or None,
        }
    return [states.get(u, {"unit": u, "state": "unknown"}) for u in units]


@dataclass(frozen=True)
class Listener:
    port: int
    address: str
    uid: int


def _hex_addr(h: str) -> str:
    if len(h) == 8:
        return ".".join(str(int(h[i : i + 2], 16)) for i in (6, 4, 2, 0))
    # IPv6 as four little-endian 32-bit words.
    words = [h[i : i + 8] for i in range(0, 32, 8)]
    raw = b"".join(bytes.fromhex(w)[::-1] for w in words)
    import ipaddress

    return str(ipaddress.IPv6Address(raw))


def listeners(proc: Path = Path("/proc/net")) -> list[Listener]:
    """TCP listening sockets from /proc/net/tcp{,6} (state 0A), with the owner's uid."""
    out: list[Listener] = []
    for name in ("tcp", "tcp6"):
        try:
            lines = (proc / name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            f = line.split()
            if len(f) < 8 or f[3] != "0A":
                continue
            addr, port = f[1].split(":")
            out.append(Listener(int(port, 16), _hex_addr(addr), int(f[7])))
    return out


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def port_report(cfg: KamuConfig, proc: Path = Path("/proc/net")) -> list[dict[str, Any]]:
    """Ports kamu cares about: who should own them and who is listening now."""
    n = cfg.network
    _, swap_port = parse_hostport(n.llama_swap_listen)
    wanted: list[tuple[int, str, str | None]] = [(swap_port, "llama-swap", cfg.users.model)]
    if cfg.model.server is not None:
        for p in range(n.llama_server_port_start, n.llama_server_port_end + 1):
            wanted.append((p, "llama-server", cfg.users.model))
    for m in cfg.mcp:
        if m.url:
            try:
                from urllib.parse import urlsplit

                port = urlsplit(m.url).port
            except ValueError:
                port = None
            if port:
                wanted.append((port, f"mcp {m.name}", None))
    for g in cfg.firewall.guards:
        wanted.append((g.port, g.label, None))
    for r in n.reserved:
        wanted.append((r.port, r.owner, None))
    live: dict[int, list[Listener]] = {}
    for listener in listeners(proc):
        live.setdefault(listener.port, []).append(listener)
    seen: set[int] = set()
    out = []
    for port, label, owner in wanted:
        if port in seen:
            continue
        seen.add(port)
        ls = live.get(port, [])
        # llama-server ports are idle unless a model is loaded; only report the busy ones.
        if label == "llama-server" and not ls:
            continue
        entry: dict[str, Any] = {
            "port": port,
            "label": label,
            "listening": bool(ls),
            "addresses": sorted({x.address for x in ls}),
            "users": sorted({_user(x.uid) for x in ls}),
        }
        entry["exposed"] = any(not _is_loopback(a) for a in entry["addresses"])
        if owner and ls and owner not in entry["users"]:
            entry["unexpected_owner"] = True
        out.append(entry)
    return out


def _is_loopback(addr: str) -> bool:
    return addr.startswith("127.") or addr in ("::1", "::ffff:127.0.0.1") or addr.startswith("::ffff:127.")


def user_report(cfg: KamuConfig) -> list[dict[str, Any]]:
    u = cfg.users
    rows: list[tuple[str, str]] = [(u.model, "model"), (u.gateway, "gateway")]
    if u.operator:
        rows.append((u.operator, "operator"))
    out: list[dict[str, Any]] = []
    for name, role in rows:
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            out.append({"user": name, "role": role, "exists": False})
            continue
        groups = sorted({g.gr_name for g in grp.getgrall() if name in g.gr_mem} | {grp.getgrgid(pw.pw_gid).gr_name})
        entry: dict[str, Any] = {"user": name, "role": role, "exists": True, "uid": pw.pw_uid, "groups": groups}
        if role != "operator":
            entry["privileged_groups"] = sorted(set(groups) & PRIVILEGED_GROUPS)
            entry["login_shell"] = pw.pw_shell not in (
                "/usr/sbin/nologin",
                "/sbin/nologin",
                "/bin/false",
                "/usr/bin/false",
            )
        out.append(entry)
    for gname in (u.cli_group, u.admin_group, u.app_group):
        try:
            members = sorted(grp.getgrnam(gname).gr_mem)
        except KeyError:
            out.append({"group": gname, "exists": False})
            continue
        out.append({"group": gname, "exists": True, "members": members})
    return out


def gpu_report(drm: Path = Path("/sys/class/drm")) -> list[dict[str, Any]]:
    """VRAM use per AMD GPU (amdgpu exposes it in sysfs; other drivers are skipped)."""
    out: list[dict[str, Any]] = []
    try:
        cards = sorted(p for p in drm.iterdir() if p.name.startswith("card") and "-" not in p.name)
    except OSError:
        return out
    for card in cards:
        dev = card / "device"
        try:
            used = int((dev / "mem_info_vram_used").read_text())
            total = int((dev / "mem_info_vram_total").read_text())
        except (OSError, ValueError):
            continue
        busy = None
        with contextlib.suppress(OSError, ValueError):
            busy = int((dev / "gpu_busy_percent").read_text())
        out.append({"card": card.name, "vram_used_bytes": used, "vram_total_bytes": total, "busy_percent": busy})
    return out


def container_states(cfg: KamuConfig, runner: Runner = run) -> list[dict[str, Any]]:
    """Needs access to the container engine (the helper has it; service users must not)."""
    out = []
    for c in cfg.services.containers:
        engine = "/usr/bin/docker" if c.engine == "docker" else "/usr/bin/podman"
        code, text = runner([engine, "inspect", "--format", "{{.State.Status}}|{{.State.Health}}", "--", c.name], 10)
        status, _, health = text.strip().partition("|")
        out.append(
            {
                "container": c.name,
                "label": c.label or c.name,
                "state": status if code == 0 and status else "unknown",
                "health": None if health in ("", "<nil>") else health.strip("{} ").split(" ")[0] or None,
            }
        )
    return out


def system_probe(cfg: KamuConfig, runner: Runner = run) -> dict[str, Any]:
    """The probe the gateway's `system` message uses (no root, no container engine)."""
    return {
        "services": unit_states(cfg, runner=runner),
        "ports": port_report(cfg),
        "users": user_report(cfg),
        "gpu": gpu_report(),
        "versions": {"python": platform.python_version()},
    }
