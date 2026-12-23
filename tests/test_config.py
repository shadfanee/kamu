from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from kamu.config.load import ConfigError, check_host, config_warnings, load_config, parse_config
from kamu.config.schema import KamuConfig, ModelCfg

from .conftest import EXAMPLES


def _example_data() -> dict:  # type: ignore[type-arg]
    import tomllib

    return tomllib.loads((EXAMPLES / "kamu.example.toml").read_text())


def test_example_config_is_valid() -> None:
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    assert cfg.network.llama_swap_port == 5790
    assert cfg.model_base_url == "http://127.0.0.1:5790"
    assert cfg.context_max_tokens == 24576
    assert [m.name for m in cfg.mcp] == ["mail"]
    assert [m.name for m in cfg.mcp_servers] == ["mail", "web", "files", "term"]
    assert config_warnings(cfg) == []  # the example is sized so one turn always fits


def test_empty_config_uses_safe_defaults() -> None:
    cfg = parse_config("")
    assert cfg.mcp == ()
    assert cfg.gateway.cli.enabled is False
    assert cfg.gateway.log_content is False
    assert cfg.gateway.socket_mode == "0660"
    assert cfg.helper.app_enabled is False


def test_env_var_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, example_toml: str) -> None:
    p = tmp_path / "k.toml"
    p.write_text(example_toml)
    monkeypatch.setenv("KAMU_CONFIG", str(p))
    assert load_config().deployment.name == "example"


def bad(toml: str) -> list[str]:
    with pytest.raises(ConfigError) as e:
        parse_config(toml)
    return e.value.problems


def test_missing_file() -> None:
    with pytest.raises(ConfigError, match="file not found"):
        load_config("/nonexistent/kamu.toml")


def test_invalid_toml() -> None:
    assert "not valid TOML" in bad("[network")[0]


def test_unknown_key_is_named() -> None:
    problems = bad("[network]\nllama_swap_lisen = '127.0.0.1:1'")
    assert problems == ["network.llama_swap_lisen: unknown key (check spelling against examples/kamu.example.toml)"]


@pytest.mark.parametrize(
    ("toml", "fragment"),
    [
        (
            "[network]\nreserved=[{port=5790, owner='web ui'}]",
            "port 5790 (network.llama_swap_listen) is reserved for web ui",
        ),
        ("[network]\nreserved=[{port=5805, owner='x'}]", "is reserved for x"),
        ("[network]\nllama_swap_listen='127.0.0.1:5801'", "inside the llama-server port range"),
        ("[network]\nllama_swap_listen='0.0.0.0:5790'", "must be a loopback address"),
        ("[network]\nllama_swap_listen='localhost:5790'", "must be an IP address literal"),
        ("[network]\nllama_server_port_start=6000\nllama_server_port_end=5999", "port_end must be >="),
        ("[[mcp]]\nname='m'\nurl='http://127.0.0.1:5800/mcp'", "kamu assigns"),
        ("[[mcp]]\nname='m'\nurl='http://192.0.2.5:7100/mcp'", "not loopback"),
        ("[[mcp]]\nname='m'\nurl='http://user:pw@127.0.0.1:7100/mcp'", "must not contain credentials"),
        ("[[mcp]]\nname='m'\ntransport='stdio'", "needs command"),
        ("[[mcp]]\nname='kamu'\nurl='http://127.0.0.1:7100/mcp'", "reserved for built-in"),
        ("[[mcp]]\nname='m'\nurl='http://127.0.0.1:7100/mcp'\nstatus_key='m'", "set both status_key and status_tool"),
        (
            "[[mcp]]\nname='m'\nurl='http://127.0.0.1:7100/mcp'\nstatus_key='model'\nstatus_tool='x'",
            "clashes with a built-in",
        ),
        ("[gateway]\nsocket_mode='0666'", "must not grant access to 'other'"),
        ("[users]\ngateway='root'", "root is not allowed"),
        ("[users]\nmodel='agent'", "must be different users"),
        ("[users]\noperator='Bad Name'", "not a valid user or group name"),
        ("[paths]\npolicy='/etc/kamu/my policy.toml'", "only letters"),
        ("[paths]\npolicy='/etc/kamu/../shadow'", "'..'"),
        ("[paths]\npolicy='relative.toml'", "absolute path"),
        ("[paths]\nstate_dir='/srv/kamu'", "under /var/lib/"),
        ("[services]\nrestartable=['sshd.service']", "not one of kamu's units"),
        ("[services]\napp_restartable=['kamu-firewall.service']", "must also be in services.restartable"),
        (
            "[services]\nrestartable=['kamu-firewall.service']\napp_restartable=['kamu-firewall.service']",
            "only contain the gateway and model units",
        ),
        ("[services]\ngateway_unit='kamu.service\\nExecStart=/bin/sh'", "not a valid systemd unit name"),
        ("[[firewall.guards]]\nport=7100\nusers=['@operator']\nlabel='x'", "users.operator is not set"),
        ("[[firewall.guards]]\nport=5790\nusers=['@gateway']\nlabel='x'", "generated automatically"),
        ("[[firewall.guards]]\nport=7100\nusers=[]\nlabel='x'", "at least one user"),
        ("[[firewall.guards]]\nport=7100\nusers=['@gateway']\nlabel='x\\ny'", "should match pattern"),
        ("[units.model]\nmemory_max='lots'", "not a size"),
        ("[units.model]\ndevice_allow=['/dev/kfd rw; rm']", "is not '<device> <rwm>'"),
    ],
)
def test_rejections(toml: str, fragment: str) -> None:
    problems = bad(toml)
    assert any(fragment in p for p in problems), problems


SERVER = "[model.server]\nmodel_file='/var/lib/llm/models/m.gguf'\n"


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        ("['--port', '8000']", "must not contain --port"),
        ("['-hf', 'org/model']", "must not contain -hf"),
        ("['--host=0.0.0.0']", "must not contain --host"),
        ("['-m', '/x.gguf']", "must not contain -m"),
        ("['--temp', '1; rm -rf /']", "not allowed"),
        ("['--chat-template', '{{x}}']", "not allowed"),
        ("['a b']", "not allowed"),
    ],
)
def test_model_args_rejections(args: str, fragment: str) -> None:
    problems = bad(SERVER + f"args={args}")
    assert any(fragment in p for p in problems), problems


def test_model_env_rejection() -> None:
    assert any("NAME=value" in p for p in bad(SERVER + "env=['FOO=$(id)']"))


def test_negative_number_args_allowed() -> None:
    cfg = parse_config(SERVER + "args=['--reasoning-budget', '-1', '-ot', 'per_layer_token_embd=CPU']")
    assert cfg.model.server is not None
    assert cfg.model.server.args[1] == "-1"


def test_frozen() -> None:
    cfg = parse_config("")
    with pytest.raises(Exception):
        cfg.gateway.max_tool_calls = 99  # type: ignore[misc]


# --- host checks -----------------------------------------------------------


def _fake_binary(tmp_path: Path, help_text: str) -> Path:
    b = tmp_path / "llama-server"
    b.write_text("#!/bin/sh\ncat <<'EOF'\n" + help_text + "\nEOF\n")
    b.chmod(b.stat().st_mode | stat.S_IXUSR)
    return b


def test_check_host_flags(tmp_path: Path) -> None:
    import getpass
    import grp

    me = getpass.getuser()
    my_group = grp.getgrgid(os.getgid()).gr_name
    binary = _fake_binary(tmp_path, "-ngl, --gpu-layers N   layers\n-fa, --flash-attn [on|off]\n--temp N")
    model = tmp_path / "m.gguf"
    model.write_bytes(b"GGUF")
    swap = tmp_path / "llama-swap"
    swap.write_text("")
    policy = tmp_path / "policy.toml"
    policy.write_text("")
    toml = f"""
[users]
model = "{me}"
gateway = "nosuchuser-kamu"
cli_group = "{my_group}"
admin_group = "nosuchgroup-kamu"
app_group = "{my_group}x"
model_groups = []
[paths]
llama_server = "{binary}"
llama_swap = "{swap}"
policy = "{policy}"
system_prompt = "{tmp_path}/none.md"
[model.server]
model_file = "{model}"
args = ["-ngl", "99", "-fa", "on", "--temp", "0.7", "--no-such-flag", "--reasoning-budget", "-1"]
hardening_args = []
"""
    report = check_host(parse_config(toml))
    errs = "\n".join(report.errors)
    flag_errors = {e.split("accept ")[1].split(" ")[0] for e in report.errors if "does not accept" in e}
    assert flag_errors == {"--no-such-flag", "--reasoning-budget"}
    assert "user 'nosuchuser-kamu' does not exist" in errs
    assert "group 'nosuchgroup-kamu' does not exist" in errs
    assert any("system prompt" in w for w in report.warnings)
    assert not report.ok


def test_config_error_render() -> None:
    e = ConfigError("x.toml", ["a: bad", "b: worse"])
    assert e.render() == "x.toml is not valid:\n  - a: bad\n  - b: worse"


def test_model_validate_direct() -> None:
    KamuConfig.model_validate({})


@pytest.mark.parametrize(
    "arg",
    [
        "--tools",
        "--tools=all",
        "--agent",
        "-ag",
        "--mcp-servers-json",
        "--ui-mcp-proxy",
        "--allow-unauthenticated-tools",
        "--rpc",
        "--props",
    ],
)
def test_llama_server_tool_flags_refused(arg: str) -> None:
    data = _example_data()
    data["model"]["server"]["args"] = [*data["model"]["server"]["args"], arg, "x"] if "=" not in arg else [arg]
    with pytest.raises(ValidationError, match="outside kamu's permission engine"):
        KamuConfig.model_validate(data)


@pytest.mark.parametrize("env", ["LLAMA_ARG_TOOLS=all", "LLAMA_ARG_AGENT=1", "LD_PRELOAD=/x.so", "PATH=/tmp"])
def test_model_env_refused(env: str) -> None:
    data = _example_data()
    data["model"]["server"]["env"] = [env]
    with pytest.raises(ValidationError, match="may not be set here"):
        KamuConfig.model_validate(data)


def test_hardening_args_rendered_and_overridable() -> None:
    from kamu.render.renderer import render_bundle

    data = _example_data()
    cfg = KamuConfig.model_validate(data)
    swap = next(f for f in render_bundle(cfg) if f.kind == "llama-swap").content
    assert "--no-agent" in swap and "--no-ui-mcp-proxy" in swap
    data["model"]["server"]["hardening_args"] = []
    swap = next(f for f in render_bundle(KamuConfig.model_validate(data)) if f.kind == "llama-swap").content
    assert "--no-agent" not in swap
    data["model"]["server"]["hardening_args"] = ["--agent"]
    with pytest.raises(ValidationError):
        KamuConfig.model_validate(data)


@pytest.mark.parametrize("name", ["local-model", "llama3:8b", "org/model", "hf.co/org/model-GGUF:Q4_K_M"])
def test_model_ids_of_common_servers(name: str) -> None:
    assert ModelCfg(id=name).id == name


@pytest.mark.parametrize("name", ["", "/model", "a b", 'a"b', "a\nb", "a\\b", "a{b}", "a$b", "x" * 129])
def test_model_ids_that_could_break_generated_files(name: str) -> None:
    with pytest.raises(ValidationError):
        ModelCfg(id=name)
