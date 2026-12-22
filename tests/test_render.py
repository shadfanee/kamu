"""Golden-file tests for generated files. Update with: KAMU_UPDATE_GOLDEN=1 uv run pytest tests/test_render.py"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kamu.config.load import load_config, parse_config
from kamu.render import diff_bundle, render_bundle
from kamu.render.renderer import arg_lines

from .conftest import EXAMPLES

GOLDEN = Path(__file__).parent / "golden"
UPDATE = os.environ.get("KAMU_UPDATE_GOLDEN") == "1"


def golden_name(path: str) -> str:
    return path.strip("/").replace("/", "__")


def test_golden_files() -> None:
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    bundle = render_bundle(cfg)
    names = {golden_name(f.path) for f in bundle}
    if UPDATE:
        for old in GOLDEN.glob("*"):
            old.unlink()
        for f in bundle:
            (GOLDEN / golden_name(f.path)).write_text(f.content)
    on_disk = {p.name for p in GOLDEN.glob("*")}
    assert names == on_disk, "golden set changed; run with KAMU_UPDATE_GOLDEN=1 and review the diff"
    for f in bundle:
        assert f.content == (GOLDEN / golden_name(f.path)).read_text(), f.path


def test_bundle_paths_and_actions() -> None:
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    by_path = {f.path: f for f in render_bundle(cfg)}
    assert set(by_path) == {
        "/etc/kamu/llama-swap.yaml",
        "/etc/systemd/system/kamu-llm.service",
        "/etc/systemd/system/kamu.service",
        "/etc/systemd/system/kamu.socket",
        "/etc/systemd/system/kamu-cli.socket",
        "/etc/systemd/system/kamu-helper.service",
        "/etc/systemd/system/kamu-helper-admin.socket",
        "/etc/kamu/nftables-kamu.nft",
        "/etc/systemd/system/kamu-firewall.service",
        "/etc/systemd/system/kamu-web.socket",
        "/etc/systemd/system/kamu-web.service",
        "/etc/systemd/system/kamu-files.socket",
        "/etc/systemd/system/kamu-files.service",
        "/etc/systemd/system/kamu-term.socket",
        "/etc/systemd/system/kamu-term.service",
    }
    assert by_path["/etc/systemd/system/kamu-files.service"].restart == ("kamu-files.service",)
    assert by_path["/etc/systemd/system/kamu-web.service"].restart == ("kamu-web.service",)
    assert by_path["/etc/kamu/llama-swap.yaml"].restart == ("kamu-llm.service",)
    assert by_path["/etc/kamu/nftables-kamu.nft"].reload == ("kamu-firewall.service",)
    assert by_path["/etc/systemd/system/kamu-helper.service"].restart == ()
    assert all(f.mode == 0o644 for f in by_path.values())


def test_every_value_comes_from_config() -> None:
    """Change every port, user and path; none of the defaults may survive."""
    toml = """
[users]
model = "mdl"
gateway = "gw"
cli_group = "cg"
admin_group = "ag"
app_group = "pg"
model_groups = ["gpu"]
operator = "op"
[paths]
config_dir = "/srv/conf"
config_file = "/srv/conf/k.toml"
state_dir = "/var/lib/zz-state"
kamu_bin_dir = "/srv/bin"
llama_server = "/srv/ls/server"
llama_swap = "/srv/ls/swap"
model_state_dir = "/var/lib/zz-model"
llama_swap_config = "/srv/conf/swap.yaml"
nftables_file = "/srv/conf/fw.nft"
nft = "/srv/sbin/nft"
systemd_dir = "/srv/units"
credstore = "/srv/creds"
[network]
llama_swap_listen = "127.0.0.1:4000"
llama_server_port_start = 4001
llama_server_port_end = 4002
[gateway]
socket = "/run/zz/g.sock"
[gateway.cli]
enabled = true
path = "/run/zz/c.sock"
[helper]
admin_socket = "/run/zzh/a.sock"
app_socket = "/run/zzh/p.sock"
app_enabled = true
[model]
id = "mymodel"
[model.server]
model_file = "/var/lib/zz-model/models/f.gguf"
args = ["-c", "1024"]
ttl = 77
[[mcp]]
name = "srv"
url = "http://127.0.0.1:4100/mcp"
bearer_credential = "srv-token"
[[firewall.guards]]
port = 4100
users = ["@gateway"]
label = "srv"
[[firewall.guards]]
port = 4180
users = ["@operator"]
label = "ui"
[services]
gateway_unit = "g.service"
gateway_socket_unit = "g.socket"
cli_socket_unit = "c.socket"
model_unit = "m.service"
helper_unit = "h.service"
helper_admin_socket_unit = "ha.socket"
helper_app_socket_unit = "hp.socket"
firewall_unit = "f.service"
restartable = ["g.service", "m.service"]
app_restartable = ["g.service"]
"""
    cfg = parse_config(toml)
    bundle = render_bundle(cfg)
    text = "\n".join(f.path + "\n" + f.content for f in bundle)
    for default in [
        "5790",
        "5800",
        "5809",
        "/etc/kamu",
        "/opt/",
        "/var/lib/llm",
        "/var/lib/kamu",
        "/run/kamu",
        '"agent"',
        "User=agent",
        "User=llm",
        "kamu-cli",
        "kamu-admin",
        "app-api",
        "render",
        "kamu.service",
        "kamu-llm",
        "/etc/systemd",
        "/usr/sbin/nft",
        "/etc/credstore",
    ]:
        assert default not in text, f"default {default!r} leaked into rendered output"
    for value in [
        "4000",
        "4001-4002",
        "4100",
        "4180",
        '"op"',
        '"gw"',
        '"mdl"',
        "User=gw",
        "User=mdl",
        "SocketGroup=pg",
        "SocketGroup=cg",
        "SocketGroup=ag",
        "/srv/ls/server",
        "/srv/units/m.service",
        "ttl: 77",
        "mymodel",
        "LoadCredentialEncrypted=srv-token:/srv/creds/srv-token",
        "StateDirectory=zz-state",
    ]:
        assert value in text, value


def test_no_model_server_means_no_model_files() -> None:
    bundle = render_bundle(parse_config("[firewall]\nenabled=false"))
    paths = {f.path for f in bundle}
    assert not any("llama" in p or "llm" in p or p.endswith(".nft") or "firewall" in p for p in paths)


def test_ipv6_listen() -> None:
    cfg = parse_config("[network]\nllama_swap_listen='[::1]:5790'\n[model.server]\nmodel_file='/var/lib/llm/m.gguf'")
    swap = next(f for f in render_bundle(cfg) if f.kind == "llama-swap")
    assert "--host ::1" in swap.content
    assert 'proxy: "http://[::1]:${PORT}"' in swap.content
    assert cfg.model_base_url == "http://[::1]:5790"


def test_template_override(tmp_path: Path) -> None:
    (tmp_path / "gateway.socket.j2").write_text("# custom {{ gateway.socket }}\n")
    cfg = parse_config("")
    f = next(f for f in render_bundle(cfg, template_dir=str(tmp_path)) if f.path.endswith("kamu.socket"))
    assert f.content == "# custom /run/kamu/gateway.sock\n"


def test_arg_lines() -> None:
    assert arg_lines(("-ngl", "99", "-ot", "a=CPU", "--jinja", "--budget", "-1", "--x", "-0.5")) == [
        "-ngl 99",
        "-ot a=CPU",
        "--jinja",
        "--budget -1",
        "--x -0.5",
    ]


def test_diff(tmp_path: Path) -> None:
    cfg = parse_config(f"[paths]\nsystemd_dir='{tmp_path}'\n[firewall]\nenabled=false")
    bundle = render_bundle(cfg)
    d = diff_bundle(bundle)
    assert f"{tmp_path}/kamu.service (rendered)" in d
    for f in bundle:
        Path(f.path).write_text(f.content)
    assert diff_bundle(bundle) == ""


@pytest.mark.parametrize("unit", ["kamu.service", "kamu-llm.service"])
def test_units_are_hardened(unit: str) -> None:
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    f = next(f for f in render_bundle(cfg) if f.path.endswith("/" + unit))
    for line in [
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "CapabilityBoundingSet=\n",
        "SystemCallFilter=@system-service",
        "IPAddressDeny=any",
        "IPAddressAllow=localhost",
        "MemoryMax=",
    ]:
        assert line in f.content, (unit, line)
