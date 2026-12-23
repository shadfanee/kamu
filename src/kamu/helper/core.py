"""kamu-helper: the only kamu component that runs as root.

It does a fixed list of things, each with fixed arguments:

admin socket (members of users.admin_group, checked with SO_PEERCRED):
  status, restart, journal, user-check, firewall-reload,
  config-check, config-apply, policy-check, policy-apply

app socket (members of users.app_group, every change signed by a paired device):
  status, restart (only services.app_restartable)

It never runs a shell, never takes a path or a command from a request, and
renders generated files itself from root-owned templates. config-apply
refuses changes to [paths], [users], [services], [helper], web access, the
shared folder and the model unit's device list: those decide where root
writes and what runs as whom,
so they change only through the installer, run with sudo.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import grp
import json
import logging
import os
import pwd
import re
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from kamu.approvals.registry import DeviceRegistry
from kamu.approvals.signing import SignatureFormatError, control_message, verify
from kamu.config.load import ConfigError, check_host, check_policy_against_config, load_config, parse_config
from kamu.config.policy import Policy
from kamu.config.schema import KamuConfig
from kamu.render.renderer import RenderedFile, render_bundle
from kamu.system import probe

log = logging.getLogger("kamu.helper")

MAX_CONFIG_BYTES = 256 * 1024
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
LOCKED_SECTIONS = ("paths", "users", "services", "helper")
WEB_LOCKED = ("enabled", "user", "socket", "dns_servers", "search_provider", "search_credential", "searxng_address")
# Which folder kamu-files serves, as which user and group, and where it listens.
FILES_LOCKED = ("enabled", "user", "group", "root", "socket", "write")
# Whether the sandbox exists, as whom it runs, its shell and its limits.
TERM_LOCKED = ("enabled", "user", "socket", "shell", "cpu_quota", "max_copy_bytes")


class HelperError(Exception):
    def __init__(self, code: str, detail: str = "", problems: list[str] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.problems = problems or []


@dataclass(frozen=True)
class Peer:
    uid: int
    gid: int
    pid: int


def peer_in_group(peer: Peer, group: str) -> bool:
    if peer.uid == 0:
        return True
    try:
        gid = grp.getgrnam(group).gr_gid
        pw = pwd.getpwuid(peer.uid)
    except KeyError:
        return False
    return gid in os.getgrouplist(pw.pw_name, pw.pw_gid)


def locked_changes(cur: KamuConfig, new: KamuConfig) -> list[str]:
    a, b = cur.model_dump(mode="json"), new.model_dump(mode="json")
    out = [f"[{s}] can't be changed here (use the installer)" for s in LOCKED_SECTIONS if a[s] != b[s]]
    if a["units"]["model"]["device_allow"] != b["units"]["model"]["device_allow"]:
        out.append("units.model.device_allow can't be changed here (use the installer)")
    if a["firewall"]["table"] != b["firewall"]["table"]:
        out.append("firewall.table can't be changed here (use the installer)")
    # Whether an internet-facing unit exists, which user it runs as, where it
    # listens, which DNS servers it may reach and which credential it loads.
    for key in WEB_LOCKED:
        if a["web"][key] != b["web"][key]:
            out.append(f"web.{key} can't be changed here (use the installer)")
    for key in FILES_LOCKED:
        if a["files"][key] != b["files"][key]:
            out.append(f"files.{key} can't be changed here (use the installer)")
    for key in TERM_LOCKED:
        if a["term"][key] != b["term"][key]:
            out.append(f"term.{key} can't be changed here (use the installer)")
    if a["units"]["term"] != b["units"]["term"]:
        out.append("units.term can't be changed here (use the installer)")
    return out


def _diff(path: str, old: str | None, new: str | None) -> str:
    return "".join(
        difflib.unified_diff(
            (old or "").splitlines(keepends=True),
            (new or "").splitlines(keepends=True),
            f"{path} (current)" if old is not None else "/dev/null",
            f"{path} (new)" if new is not None else "/dev/null",
        )
    )


def atomic_write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(f".{path.name}.kamu-tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


@dataclass
class Plan:
    files: list[RenderedFile]
    changed: list[RenderedFile]
    old: dict[str, str | None]
    units: list[str]
    daemon_reload: bool

    def diff(self) -> str:
        return "".join(_diff(f.path, self.old[f.path], f.content) for f in self.changed)


@dataclass
class Helper:
    config_path: Path
    state_dir: Path
    runner: probe.Runner = probe.run
    clock: Callable[[], float] = time.time
    settle_seconds: float = 3.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # ---- helpers ----

    def cfg(self) -> KamuConfig:
        return load_config(self.config_path)

    async def _run(self, argv: list[str], timeout: float = 60) -> tuple[int, str]:
        return await asyncio.to_thread(self.runner, argv, timeout)

    async def _systemctl(self, cfg: KamuConfig, *args: str) -> tuple[int, str]:
        return await self._run([cfg.helper.systemctl, "--no-ask-password", *args])

    # ---- dispatch ----

    async def handle(self, kind: str, peer: Peer, req: dict[str, Any]) -> dict[str, Any]:
        verb = req.get("verb")
        t0 = time.monotonic()
        try:
            if not isinstance(verb, str):
                raise HelperError("bad_request", "missing verb")
            cfg = self.cfg()
            if kind == "admin":
                if not peer_in_group(peer, cfg.users.admin_group):
                    raise HelperError("forbidden", f"not in {cfg.users.admin_group}")
                result = await self._admin(cfg, verb, req)
            elif kind == "app":
                if not cfg.helper.app_enabled or not peer_in_group(peer, cfg.users.app_group):
                    raise HelperError("forbidden")
                result = await self._app(cfg, verb, req)
            else:
                raise HelperError("forbidden")
            outcome = "ok"
            resp = {"ok": True, "result": result}
        except HelperError as e:
            outcome = e.code
            resp = {"ok": False, "error": e.code, "detail": e.detail, "problems": e.problems}
        except ConfigError as e:
            outcome = "config_error"
            resp = {"ok": False, "error": "config_error", "detail": e.source, "problems": e.problems}
        except Exception:
            log.exception("helper: %s failed", verb)
            outcome = "internal"
            resp = {"ok": False, "error": "internal"}
        log.info(
            "verb=%s socket=%s uid=%d pid=%d target=%s outcome=%s ms=%d",
            verb if isinstance(verb, str) and len(verb) < 32 else "?",
            kind,
            peer.uid,
            peer.pid,
            req.get("unit") or req.get("target") or "-",
            outcome,
            (time.monotonic() - t0) * 1000,
        )
        return resp

    async def _admin(self, cfg: KamuConfig, verb: str, req: dict[str, Any]) -> Any:
        match verb:
            case "status":
                return await self.status(cfg)
            case "restart":
                return await self.restart(cfg, _str(req, "unit"), cfg.services.restartable)
            case "journal":
                return await self.journal(cfg, _str(req, "unit"), req.get("lines", 100))
            case "user-check":
                return await asyncio.to_thread(self.user_check, cfg)
            case "firewall-reload":
                return await self.firewall_reload(cfg)
            case "config-check":
                plan, _ = self.plan_config(cfg, _str(req, "toml"))
                return {"changed": [f.path for f in plan.changed], "restart": plan.units, "diff": plan.diff()}
            case "config-apply":
                async with self._lock:
                    return await self.config_apply(cfg, _str(req, "toml"), req.get("expect_diff_sha256"))
            case "policy-check":
                plan = self.plan_policy(cfg, _str(req, "toml"))
                return {"changed": [f.path for f in plan.changed], "restart": plan.units, "diff": plan.diff()}
            case "policy-apply":
                async with self._lock:
                    plan = self.plan_policy(cfg, _str(req, "toml"))
                    return await self.apply(cfg, plan)
        raise HelperError("unknown_verb", verb[:32])

    async def _app(self, cfg: KamuConfig, verb: str, req: dict[str, Any]) -> Any:
        if verb == "status":
            st = await self.status(cfg)
            return {"services": st["services"], "containers": st["containers"]}
        if verb != "restart":
            raise HelperError("unknown_verb", verb[:32])
        target = _str(req, "target")
        self.check_signed(cfg, "restart", target, req)
        return await self.restart(cfg, target, cfg.services.app_restartable)

    # ---- signed requests ----

    def check_signed(self, cfg: KamuConfig, verb: str, target: str, req: dict[str, Any]) -> None:
        ts, nonce, device_id, sig = req.get("timestamp"), req.get("nonce"), req.get("device_id"), req.get("signature")
        if not (isinstance(ts, int) and not isinstance(ts, bool) and isinstance(nonce, str)):
            raise HelperError("bad_request", "timestamp and nonce required")
        if not (isinstance(device_id, str) and isinstance(sig, str)):
            raise HelperError("bad_request", "device_id and signature required")
        if not NONCE_RE.fullmatch(nonce):
            raise HelperError("bad_request", "bad nonce")
        now = int(self.clock())
        if abs(now - ts) > cfg.helper.request_window:
            raise HelperError("rejected", "timestamp_out_of_window")
        dev = DeviceRegistry(Path(cfg.paths.device_registry)).get(device_id)
        if dev is None:
            raise HelperError("rejected", "unknown_device")
        if dev.revoked:
            raise HelperError("rejected", "revoked_device")
        try:
            msg = control_message(verb, target, ts, nonce)
        except SignatureFormatError as e:
            raise HelperError("bad_request", str(e)) from None
        if not verify(dev.approval_key, msg, sig):
            raise HelperError("rejected", "bad_signature")
        self._use_nonce(cfg, nonce, now)

    def _use_nonce(self, cfg: KamuConfig, nonce: str, now: int) -> None:
        path = self.state_dir / "nonces.json"
        try:
            seen: dict[str, int] = json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            seen = {}
        horizon = now - 2 * cfg.helper.request_window - 5
        seen = {k: v for k, v in seen.items() if isinstance(v, int) and v >= horizon}
        if nonce in seen:
            raise HelperError("rejected", "replayed_nonce")
        seen[nonce] = now
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(path, json.dumps(seen).encode(), 0o600)

    # ---- read-only verbs ----

    async def status(self, cfg: KamuConfig) -> dict[str, Any]:
        services = await asyncio.to_thread(probe.unit_states, cfg, None, self.runner)
        containers = await asyncio.to_thread(probe.container_states, cfg, self.runner)
        return {
            "services": services,
            "containers": containers,
            "ports": await asyncio.to_thread(probe.port_report, cfg),
            "gpu": await asyncio.to_thread(probe.gpu_report),
        }

    async def journal(self, cfg: KamuConfig, unit: str, lines: Any) -> dict[str, Any]:
        allowed = {*cfg.all_units, *cfg.services.watch}
        if unit not in allowed:
            raise HelperError("forbidden", "not one of kamu's units")
        if not isinstance(lines, int) or isinstance(lines, bool) or not 1 <= lines <= cfg.helper.journal_lines_max:
            raise HelperError("bad_request", f"lines must be 1..{cfg.helper.journal_lines_max}")
        code, out = await self._run(
            [cfg.helper.journalctl, "--no-pager", "-q", "-o", "short-iso", "-n", str(lines), "-u", unit], 30
        )
        return {"unit": unit, "text": out, "exit_code": code}

    def user_check(self, cfg: KamuConfig) -> dict[str, Any]:
        # Never execute the model binary as root: flag checks are for kamu-ctl as a user.
        r = check_host(cfg, check_binary=False)
        return {"errors": r.errors, "warnings": r.warnings, "users": probe.user_report(cfg)}

    # ---- changes ----

    async def restart(self, cfg: KamuConfig, unit: str, allowed: tuple[str, ...]) -> dict[str, Any]:
        if unit not in allowed:
            raise HelperError("forbidden", "unit is not restartable")
        code, _ = await self._systemctl(cfg, "restart", "--", unit)
        if code != 0:
            raise HelperError("failed", f"systemctl restart exited {code}")
        return {"unit": unit, "restarted": True}

    async def firewall_reload(self, cfg: KamuConfig) -> dict[str, Any]:
        if not cfg.firewall.enabled:
            raise HelperError("disabled", "firewall.enabled is false")
        code, out = await self._run([cfg.paths.nft, "-c", "-f", cfg.paths.nftables_file])
        if code != 0:
            raise HelperError("invalid", "nft rejected the rules file", [out[-2000:]])
        return await self.restart(cfg, cfg.services.firewall_unit, (cfg.services.firewall_unit,))

    def _check_paths(self, cfg: KamuConfig, files: list[RenderedFile]) -> None:
        roots = [cfg.paths.config_dir.rstrip("/") + "/", cfg.paths.systemd_dir.rstrip("/") + "/"]
        for f in files:
            if not any(f.path.startswith(r) for r in roots) or "/." in f.path:
                raise HelperError("forbidden", f"refusing to write {f.path}")

    def _plan(self, cfg: KamuConfig, files: list[RenderedFile]) -> Plan:
        self._check_paths(cfg, files)
        old = {f.path: _read(f.path) for f in files}
        changed = [f for f in files if old[f.path] != f.content]
        units: list[str] = []
        for f in changed:
            for u in (*f.restart, *f.reload):
                if u not in units:
                    units.append(u)
        return Plan(files, changed, old, units, any(f.kind == "systemd" for f in changed))

    def plan_config(self, cur: KamuConfig, text: str) -> tuple[Plan, KamuConfig]:
        if len(text.encode()) > MAX_CONFIG_BYTES:
            raise HelperError("too_large")
        if str(self.config_path) != cur.paths.config_file:
            raise HelperError("forbidden", "the helper's --config is not paths.config_file")
        new = parse_config(text, "new kamu.toml")
        locked = locked_changes(cur, new)
        if locked:
            raise HelperError("locked", "this change needs the installer", locked)
        try:
            policy = Policy.model_validate(tomllib.loads(Path(cur.paths.policy).read_text(encoding="utf-8")))
        except FileNotFoundError:
            policy = None
        if policy is not None:
            problems = check_policy_against_config(new, policy)
            if problems:
                raise HelperError("policy_mismatch", "the current policy doesn't fit the new config", problems)
        if cur.paths.template_dir:
            _check_root_owned(Path(cur.paths.template_dir))
        bundle = render_bundle(new, cur.paths.template_dir)
        bundle.append(
            RenderedFile(cur.paths.config_file, text if text.endswith("\n") else text + "\n", 0o644, "config")
        )
        return self._plan(cur, bundle), new

    def plan_policy(self, cfg: KamuConfig, text: str) -> Plan:
        if len(text.encode()) > MAX_CONFIG_BYTES:
            raise HelperError("too_large")
        try:
            policy = Policy.model_validate(tomllib.loads(text))
        except (tomllib.TOMLDecodeError, ValidationError) as e:
            raise HelperError("invalid", "policy does not validate", [str(e)[:2000]]) from None
        problems = check_policy_against_config(cfg, policy)
        if problems:
            raise HelperError("policy_mismatch", "policy doesn't fit kamu.toml", problems)
        f = RenderedFile(
            cfg.paths.policy,
            text if text.endswith("\n") else text + "\n",
            0o644,
            "policy",
            restart=(cfg.services.gateway_unit,),
        )
        return self._plan(cfg, [f])

    async def config_apply(self, cur: KamuConfig, text: str, expect: Any) -> dict[str, Any]:
        plan, new = self.plan_config(cur, text)
        if expect is not None:
            import hashlib

            if hashlib.sha256(plan.diff().encode()).hexdigest() != expect:
                raise HelperError("conflict", "the files changed since you reviewed the diff; check again")
        nft = next((f for f in plan.changed if f.kind == "nftables"), None)
        if nft is not None:
            tmp = Path(cur.paths.config_dir) / ".nft-check.kamu-tmp"
            atomic_write(tmp, nft.content.encode(), 0o600)
            try:
                code, out = await self._run([cur.paths.nft, "-c", "-f", str(tmp)])
            finally:
                tmp.unlink(missing_ok=True)
            if code != 0:
                raise HelperError("invalid", "nft rejected the new rules", [out[-2000:]])
        return await self.apply(new, plan)

    async def apply(self, cfg: KamuConfig, plan: Plan) -> dict[str, Any]:
        if not plan.changed:
            return {"changed": [], "restarted": [], "rolled_back": False}
        self._write(plan.changed)
        failed = await self._activate(cfg, plan)
        if not failed:
            return {"changed": [f.path for f in plan.changed], "restarted": plan.units, "rolled_back": False}
        log.warning("apply failed (%s); rolling back", ", ".join(failed))
        for f in plan.changed:
            old = plan.old[f.path]
            if old is None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(f.path)
            else:
                atomic_write(Path(f.path), old.encode(), f.mode)
        still = await self._activate(cfg, plan)
        raise HelperError(
            "rolled_back",
            "the new files didn't come up; the old ones are back"
            + (f" (still failing: {', '.join(still)})" if still else ""),
            [f"{u} failed to start" for u in failed],
        )

    def _write(self, files: list[RenderedFile]) -> None:
        for f in files:
            atomic_write(Path(f.path), f.content.encode(), f.mode)

    async def _activate(self, cfg: KamuConfig, plan: Plan) -> list[str]:
        if plan.daemon_reload:
            await self._systemctl(cfg, "daemon-reload")
        if not plan.units:
            return []
        await self._systemctl(cfg, "restart", "--", *plan.units)
        await asyncio.sleep(self.settle_seconds)
        failed = []
        for u in plan.units:
            _, out = await self._systemctl(cfg, "is-active", "--", u)
            if out.strip() not in ("active", "activating", "reloading"):
                failed.append(u)
        return failed


def _check_root_owned(d: Path) -> None:
    """Template overrides are code for root: they must be root-owned and not writable by others."""
    if os.geteuid() != 0:
        return  # tests and dry runs
    for p in [d, *d.iterdir()]:
        st = p.lstat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            raise HelperError("forbidden", f"{p} must be owned by root and not group/other writable")


def _str(req: dict[str, Any], key: str) -> str:
    v = req.get(key)
    if not isinstance(v, str) or not v:
        raise HelperError("bad_request", f"{key} must be a string")
    return v
