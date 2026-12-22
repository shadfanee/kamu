from __future__ import annotations

import asyncio
import grp
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from kamu.approvals.signing import control_message
from kamu.helper.client import HelperFailed, helper_request
from kamu.helper.core import Helper, HelperError, Peer, locked_changes
from kamu.helper.server import bind, serve

from .helpers.keys import TestDevice, sign, write_registry

GROUP = grp.getgrgid(os.getgid()).gr_name
_OTHER = [grp.getgrgid(g).gr_name for g in os.getgroups() if g != os.getgid()]
APP_GROUP = _OTHER[0] if _OTHER else None
needs_two_groups = pytest.mark.skipif(APP_GROUP is None, reason="test user needs a second group")
ME = Peer(uid=os.getuid(), gid=os.getgid(), pid=os.getpid())
STRANGER = Peer(uid=65534, gid=65534, pid=1)


def config_text(tmp: Path, *, args: str = '"-ngl", "99"', guard_port: int = 7100, extra: str = "") -> str:
    return f"""
[users]
admin_group = "{GROUP}"
app_group = "{APP_GROUP or "kamu-test-app"}"

[paths]
config_dir = "{tmp}/etc"
config_file = "{tmp}/etc/kamu.toml"
policy = "{tmp}/etc/policy.toml"
system_prompt = "{tmp}/etc/prompt.md"
device_registry = "{tmp}/devices.json"
llama_swap_config = "{tmp}/etc/llama-swap.yaml"
nftables_file = "{tmp}/etc/kamu.nft"
systemd_dir = "{tmp}/systemd"

[helper]
app_enabled = true

[model]
backend = "llama-swap"
id = "m"

[model.server]
model_file = "/models/m.gguf"
args = [{args}]

[[mcp]]
name = "mail"
url = "http://127.0.0.1:7100/mcp"

[[firewall.guards]]
port = {guard_port}
users = ["@gateway"]
label = "mail"
{extra}
"""


class FakeSystem:
    """Stands in for systemctl, journalctl, nft and docker."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.broken: set[str] = set()
        self.nft_ok = True

    def __call__(self, argv: list[str], timeout: float) -> tuple[int, str]:
        self.calls.append(argv)
        cmd = os.path.basename(argv[0])
        if cmd == "systemctl":
            if "is-active" in argv:
                return (3, "failed\n") if argv[-1] in self.broken else (0, "active\n")
            if "show" in argv:
                return 0, ""
            return 0, ""
        if cmd == "nft":
            return (0, "") if self.nft_ok else (1, "Error: syntax error\n")
        if cmd == "journalctl":
            return 0, "2026-12-19T10:00:00 host kamu-gateway[1]: started\n"
        return 1, ""

    def restarts(self) -> list[list[str]]:
        return [c[c.index("--") + 1 :] for c in self.calls if "restart" in c]


@pytest.fixture
def env(tmp_path: Path) -> tuple[Helper, FakeSystem, Path, TestDevice]:
    (tmp_path / "etc").mkdir()
    (tmp_path / "systemd").mkdir()
    (tmp_path / "etc/kamu.toml").write_text(config_text(tmp_path))
    (tmp_path / "etc/policy.toml").write_text('version = 1\n[tools."mail.list_accounts"]\ntier = "read"\n')
    phone = TestDevice.new("phone")
    write_registry(tmp_path / "devices.json", [phone, TestDevice.new("old", revoked=True)])
    fs = FakeSystem()
    h = Helper(config_path=tmp_path / "etc/kamu.toml", state_dir=tmp_path / "state", runner=fs, settle_seconds=0)
    return h, fs, tmp_path, phone


async def admin(h: Helper, verb: str, peer: Peer = ME, **kw: Any) -> dict[str, Any]:
    return await h.handle("admin", peer, {"verb": verb, **kw})


async def test_admin_requires_group(env: Any) -> None:
    h, *_ = env
    r = await admin(h, "status", STRANGER)
    assert r == {"ok": False, "error": "forbidden", "detail": f"not in {GROUP}", "problems": []}
    assert (await admin(h, "status"))["ok"]


async def test_unknown_verb_and_bad_args(env: Any) -> None:
    h, *_ = env
    assert (await admin(h, "rm-rf"))["error"] == "unknown_verb"
    assert (await admin(h, "restart"))["error"] == "bad_request"
    assert (await h.handle("admin", ME, {}))["error"] == "bad_request"


async def test_restart_only_allowlisted(env: Any) -> None:
    h, fs, *_ = env
    assert (await admin(h, "restart", unit="kamu.service"))["ok"]
    assert fs.restarts() == [["kamu.service"]]
    for unit in ("ssh.service", "kamu-helper.service", "--all", "kamu.service; reboot"):
        assert (await admin(h, "restart", unit=unit))["error"] == "forbidden"
    assert fs.restarts() == [["kamu.service"]]


async def test_journal_limits(env: Any) -> None:
    h, fs, *_ = env
    r = await admin(h, "journal", unit="kamu.service", lines=50)
    assert r["ok"] and "started" in r["result"]["text"]
    assert fs.calls[-1][-4:] == ["-n", "50", "-u", "kamu.service"]
    assert (await admin(h, "journal", unit="sshd.service", lines=50))["error"] == "forbidden"
    assert (await admin(h, "journal", unit="kamu.service", lines=10**6))["error"] == "bad_request"
    assert (await admin(h, "journal", unit="kamu.service", lines="5; id"))["error"] == "bad_request"


async def test_config_check_shows_diff(env: Any) -> None:
    h, _fs, tmp, _ = env
    r = await admin(h, "config-check", toml=config_text(tmp))
    assert r["ok"]
    changed = r["result"]["changed"]
    assert f"{tmp}/systemd/kamu.service" in changed and f"{tmp}/etc/kamu.nft" in changed
    assert "+++" in r["result"]["diff"]


async def test_config_apply_writes_and_restarts(env: Any) -> None:
    h, fs, tmp, _ = env
    r = await admin(h, "config-apply", toml=config_text(tmp))
    assert r["ok"], r
    assert (tmp / "systemd/kamu-llm.service").exists()
    assert (tmp / "etc/llama-swap.yaml").stat().st_mode & 0o777 == 0o644
    assert [c for c in fs.calls if "daemon-reload" in c][0][-1:] == ["daemon-reload"]
    assert any(c[:3] == ["/usr/sbin/nft", "-c", "-f"] for c in fs.calls)
    # Second apply with the same text changes nothing and restarts nothing.
    fs.calls.clear()
    r = await admin(h, "config-apply", toml=config_text(tmp))
    assert r["ok"] and r["result"]["changed"] == [] and fs.restarts() == []
    # A model flag change restarts only the model unit.
    r = await admin(h, "config-apply", toml=config_text(tmp, args='"-ngl", "80"'))
    assert r["ok"]
    assert fs.restarts() == [["kamu-llm.service"]]
    assert "-ngl 80" in (tmp / "etc/llama-swap.yaml").read_text()
    assert '"-ngl", "80"' in (tmp / "etc/kamu.toml").read_text()


async def test_config_apply_rolls_back(env: Any) -> None:
    h, fs, tmp, _ = env
    assert (await admin(h, "config-apply", toml=config_text(tmp)))["ok"]
    before = (tmp / "etc/llama-swap.yaml").read_text()
    fs.broken.add("kamu-llm.service")
    r = await admin(h, "config-apply", toml=config_text(tmp, args='"-ngl", "1"'))
    assert r["error"] == "rolled_back"
    assert "kamu-llm.service failed to start" in r["problems"]
    assert (tmp / "etc/llama-swap.yaml").read_text() == before
    assert '"-ngl", "99"' in (tmp / "etc/kamu.toml").read_text()


async def test_config_apply_rejects_bad_nft(env: Any) -> None:
    h, fs, tmp, _ = env
    fs.nft_ok = False
    r = await admin(h, "config-apply", toml=config_text(tmp))
    assert r["error"] == "invalid"
    assert not (tmp / "systemd/kamu.service").exists()
    assert not list((tmp / "etc").glob(".*kamu-tmp"))


@pytest.mark.parametrize(
    ("mutate", "what"),
    [
        (lambda t, tmp: t.replace(f'systemd_dir = "{tmp}/systemd"', 'systemd_dir = "/etc/sudoers.d"'), "[paths]"),
        (lambda t, tmp: t.replace(f'admin_group = "{GROUP}"', 'admin_group = "users"'), "[users]"),
        (lambda t, tmp: t + '\n[services]\nwatch = ["ssh.service"]\n', "[services]"),
        (lambda t, tmp: t.replace("app_enabled = true", "app_enabled = false"), "[helper]"),
        (lambda t, tmp: t + '\n[units.model]\ndevice_allow = ["/dev/sda rw"]\n', "device_allow"),
    ],
)
async def test_config_apply_refuses_locked_sections(env: Any, mutate: Any, what: str) -> None:
    h, fs, tmp, _ = env
    r = await admin(h, "config-apply", toml=mutate(config_text(tmp), tmp))
    assert r["error"] == "locked", r
    assert any(what in p for p in r["problems"])
    assert fs.calls == []


async def test_config_apply_invalid_toml(env: Any) -> None:
    h, _fs, tmp, _ = env
    r = await admin(h, "config-apply", toml=config_text(tmp).replace('id = "m"', "id = "))
    assert r["error"] == "config_error"
    r = await admin(h, "config-apply", toml=config_text(tmp, args='"--x", "$(id)"'))
    assert r["error"] == "config_error"


async def test_config_apply_checks_policy_fit(env: Any) -> None:
    h, _fs, tmp, _ = env
    t = config_text(tmp).replace('name = "mail"', 'name = "post"')
    r = await admin(h, "config-apply", toml=t)
    assert r["error"] == "policy_mismatch"


async def test_config_apply_diff_guard(env: Any) -> None:
    h, _fs, tmp, _ = env
    r = await admin(h, "config-apply", toml=config_text(tmp), expect_diff_sha256="0" * 64)
    assert r["error"] == "conflict"
    diff = (await admin(h, "config-check", toml=config_text(tmp)))["result"]["diff"]
    r = await admin(
        h, "config-apply", toml=config_text(tmp), expect_diff_sha256=hashlib.sha256(diff.encode()).hexdigest()
    )
    assert r["ok"]


async def test_policy_apply(env: Any) -> None:
    h, fs, tmp, _ = env
    new = 'version = 1\n[tools."mail.list_accounts"]\ntier = "never"\n'
    r = await admin(h, "policy-apply", toml=new)
    assert r["ok"]
    assert fs.restarts() == [["kamu.service"]]
    assert "never" in (tmp / "etc/policy.toml").read_text()
    r = await admin(h, "policy-apply", toml='version = 1\n[tools."other.x"]\ntier = "read"\n')
    assert r["error"] == "policy_mismatch"
    r = await admin(h, "policy-apply", toml='version = 1\n[tools."mail.x"]\ntier = "draft"\n')
    assert r["error"] == "policy_mismatch"


async def test_firewall_reload(env: Any) -> None:
    h, fs, tmp, _ = env
    (tmp / "etc/kamu.nft").write_text("table inet kamu {}\n")
    assert (await admin(h, "firewall-reload"))["ok"]
    assert fs.restarts() == [["kamu-firewall.service"]]
    fs.nft_ok = False
    assert (await admin(h, "firewall-reload"))["error"] == "invalid"


def signed(
    phone: TestDevice, target: str, *, ts: int | None = None, nonce: str = "n" * 20, device: str = "phone"
) -> dict[str, Any]:
    ts = int(time.time()) if ts is None else ts
    return {
        "verb": "restart",
        "target": target,
        "timestamp": ts,
        "nonce": nonce,
        "device_id": device,
        "signature": sign(phone.approval_key, control_message("restart", target, ts, nonce)),
    }


@needs_two_groups
async def test_app_signed_restart(env: Any) -> None:
    h, fs, _tmp, phone = env
    r = await h.handle("app", ME, signed(phone, "kamu.service"))
    assert r["ok"], r
    assert fs.restarts() == [["kamu.service"]]
    # Replay is refused, also by a new helper process (nonces persist).
    r = await h.handle("app", ME, signed(phone, "kamu.service"))
    assert r["detail"] == "replayed_nonce"
    h2 = Helper(config_path=h.config_path, state_dir=h.state_dir, runner=fs, settle_seconds=0)
    assert (await h2.handle("app", ME, signed(phone, "kamu.service")))["detail"] == "replayed_nonce"
    assert fs.restarts() == [["kamu.service"]]


@pytest.mark.parametrize(
    ("kw", "target", "detail"),
    [
        ({"ts": 1000}, "kamu.service", "timestamp_out_of_window"),
        ({"device": "old"}, "kamu.service", "revoked_device"),
        ({"device": "tablet"}, "kamu.service", "unknown_device"),
        ({}, "kamu-firewall.service", "unit is not restartable"),
    ],
)
@needs_two_groups
async def test_app_rejections(env: Any, kw: dict[str, Any], target: str, detail: str) -> None:
    h, fs, _tmp, phone = env
    r = await h.handle("app", ME, signed(phone, target, **kw))
    assert not r["ok"] and r["detail"] == detail
    assert fs.restarts() == []


@needs_two_groups
async def test_app_bad_signature_and_no_admin_verbs(env: Any) -> None:
    h, fs, _tmp, phone = env
    req = signed(phone, "kamu.service")
    req["target"] = "kamu-llm.service"  # signature was for kamu.service
    assert (await h.handle("app", ME, req))["detail"] == "bad_signature"
    for verb in ("config-apply", "journal", "firewall-reload", "policy-apply"):
        assert (await h.handle("app", ME, {"verb": verb}))["error"] == "unknown_verb"
    assert (await h.handle("app", STRANGER, signed(phone, "kamu.service", nonce="x" * 20)))["error"] == "forbidden"
    assert fs.restarts() == []


def test_locked_changes_none_for_same(env: Any) -> None:
    h, *_ = env
    assert locked_changes(h.cfg(), h.cfg()) == []
    with pytest.raises(HelperError):
        h.plan_config(h.cfg(), "x" * (300 * 1024))


async def test_socket_round_trip(env: Any) -> None:
    h, _fs, tmp, _ = env
    path = str(tmp / "admin.sock")
    servers = await serve(h, {"admin": bind(path)})
    try:
        r = await helper_request(path, "journal", unit="kamu.service", lines=5)
        assert "started" in r["text"]
        with pytest.raises(HelperFailed) as ei:
            await helper_request(path, "restart", unit="ssh.service")
        assert ei.value.code == "forbidden"
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b"garbage\n")
        await writer.drain()
        assert json.loads(await reader.readline()) == {"ok": False, "error": "bad_request"}
        writer.close()
    finally:
        for s in servers:
            s.close()


async def test_ctl_through_helper(env: Any) -> None:
    from .test_cli import run_ctl

    h, _fs, tmp, _ = env
    path = str(tmp / "admin.sock")
    servers = await serve(h, {"admin": bind(path)})
    base = ["--config", str(tmp / "etc/kamu.toml"), "--helper-socket", path]
    try:
        new = tmp / "new.toml"
        new.write_text(config_text(tmp, args='"-ngl", "42"'))
        code, out = await run_ctl([*base, "config", "apply", str(new), "--yes"])
        assert code == 0 and "-ngl 42" in out and "Applied." in out
        code, out = await run_ctl([*base, "config", "apply", str(new), "--yes"])
        assert code == 0 and "No changes." in out
        code, out = await run_ctl([*base, "restart", "kamu-llm.service"])
        assert code == 0
        code, out = await run_ctl([*base, "restart", "ssh.service"])
        assert code == 1 and "forbidden" in out
        code, out = await run_ctl([*base, "journal", "kamu.service", "-n", "5"])
        assert code == 0 and "started" in out
        code, out = await run_ctl([*base, "services"])
        assert code == 0 and "SERVICES" in out
        locked = tmp / "locked.toml"
        locked.write_text(config_text(tmp).replace(f"{tmp}/systemd", "/etc/sudoers.d"))
        code, out = await run_ctl([*base, "config", "apply", str(locked), "--yes"])
        assert code == 1 and "locked" in out and "[paths]" in out
    finally:
        for s in servers:
            s.close()


def test_locked_changes_for_web(env: Any) -> None:
    h, *_ = env
    cur = h.cfg()
    on = cur.model_copy(update={"web": cur.web.model_copy(update={"enabled": True})})
    assert locked_changes(cur, on) == ["web.enabled can't be changed here (use the installer)"]
    other_user = on.model_copy(update={"web": on.web.model_copy(update={"user": "nobody2"})})
    assert locked_changes(on, other_user) == ["web.user can't be changed here (use the installer)"]
    limits = on.model_copy(update={"web": on.web.model_copy(update={"max_results": 3, "searches_per_day": 50})})
    assert locked_changes(on, limits) == []
