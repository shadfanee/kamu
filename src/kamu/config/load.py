"""Load and validate kamu.toml and the policy file with readable errors."""

from __future__ import annotations

import grp
import os
import pwd
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from kamu.config.policy import Policy, Tier
from kamu.config.schema import KamuConfig

DEFAULT_CONFIG = "/etc/kamu/kamu.toml"


class ConfigError(Exception):
    """A config or policy file is missing, unreadable or invalid."""

    def __init__(self, source: str, problems: list[str]) -> None:
        self.source = source
        self.problems = problems
        super().__init__(f"{source}: " + "; ".join(problems))

    def render(self) -> str:
        lines = [f"{self.source} is not valid:"]
        lines += [f"  - {p}" for p in self.problems]
        return "\n".join(lines)


def _format_validation(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(top level)"
        msg = err["msg"].removeprefix("Value error, ")
        if err["type"] == "extra_forbidden":
            msg = "unknown key (check spelling against examples/kamu.example.toml)"
        out.append(f"{loc}: {msg}")
    return out


def _read_toml(path: Path) -> dict[str, object]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ConfigError(str(path), ["file not found"]) from None
    except PermissionError:
        raise ConfigError(str(path), ["permission denied"]) from None
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(str(path), [f"not valid TOML: {e}"]) from None


def config_path(explicit: str | None = None) -> Path:
    return Path(explicit or os.environ.get("KAMU_CONFIG") or DEFAULT_CONFIG)


def parse_config(text: str, source: str = "kamu.toml") -> KamuConfig:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(source, [f"not valid TOML: {e}"]) from None
    try:
        return KamuConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(source, _format_validation(e)) from None


def load_config(path: str | Path | None = None) -> KamuConfig:
    p = config_path(str(path) if path else None)
    data = _read_toml(p)
    try:
        return KamuConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(str(p), _format_validation(e)) from None


def load_policy(path: str | Path) -> Policy:
    p = Path(path)
    data = _read_toml(p)
    try:
        return Policy.model_validate(data)
    except ValidationError as e:
        raise ConfigError(str(p), _format_validation(e)) from None


def check_policy_against_config(cfg: KamuConfig, policy: Policy) -> list[str]:
    """Problems where the policy names servers the config doesn't define."""
    from kamu.tools.builtin import BUILTIN_NAMES

    servers = {m.name for m in cfg.mcp_servers} | {"kamu"}
    problems = []
    builtins = BUILTIN_NAMES
    for name, rule in policy.tools.items():
        server = name.partition(".")[0]
        if server not in servers and rule.tier is not Tier.NEVER:
            problems.append(f"policy tool {name!r}: no MCP server named {server!r} in kamu.toml")
        if server == "kamu" and name not in builtins:
            problems.append(f"policy tool {name!r}: there is no such built-in tool")
        if rule.tier is Tier.DRAFT and server != "kamu":
            problems.append(
                f"policy tool {name!r}: only built-in tools can be Draft tier (an MCP tool may have side effects)"
            )
        if name in ("kamu.remember", "kamu.recall_private") and rule.tier not in (Tier.ACT, Tier.NEVER):
            problems.append(
                f"policy tool {name!r}: must be act (each use needs your approval) or never; "
                "the gateway refuses it at any other tier"
            )
        if server == "web" and cfg.web.enabled and rule.tier is not Tier.NEVER and not rule.egress:
            problems.append(f"policy tool {name!r}: kamu-web tools reach the internet; mark them egress = true")
        if server == "files" and cfg.files.enabled and rule.tier is not Tier.NEVER:
            if name == "files.apply_changes":
                if not cfg.files.write:
                    problems.append(f"policy tool {name!r}: files.write is off in kamu.toml")
                elif rule.tier is not Tier.ACT:
                    problems.append(
                        f"policy tool {name!r}: must be act (each change set needs your approval) or never; "
                        "the gateway refuses it at any other tier"
                    )
            elif name == "files.check_changes":
                problems.append(f"policy tool {name!r}: the gateway runs it itself before an approval; leave it out")
            elif rule.tier is not Tier.READ:
                problems.append(f"policy tool {name!r}: kamu-files' reading tools are read tier (or never)")
        if server == "term" and cfg.term.enabled and rule.tier is not Tier.NEVER:
            if name == "term.run" and rule.tier is not Tier.ACT:
                problems.append(
                    f"policy tool {name!r}: must be act (you approve every command) or never; "
                    "the gateway refuses it at any other tier"
                )
            elif name != "term.run" and rule.tier is not Tier.READ:
                problems.append(f"policy tool {name!r}: kamu-term's other tools are read tier (or never)")
            if name == "term.propose_changes" and not (
                cfg.files.write and policy.tier_of("files.apply_changes") is Tier.ACT
            ):
                problems.append(
                    f"policy tool {name!r}: needs files.write and files.apply_changes at act, "
                    "since its changes come back as a change set"
                )
    if any(r.egress and r.tier is not Tier.NEVER for r in policy.tools.values()) and not any(
        r.private for r in policy.tools.values()
    ):
        mail_like = [n for n in policy.tools if n.partition(".")[0] not in ("kamu", "web")]
        if mail_like:
            problems.append(
                "the policy has egress tools but marks no tool private; mark tools that return "
                "personal data (mail, files) private = true so web calls ask first after reading them"
            )
    for ts in {cfg.gateway.toolset, cfg.gateway.cli_toolset or cfg.gateway.toolset}:
        if policy.toolsets and ts not in policy.toolsets:
            problems.append(f"toolset {ts!r} (from [gateway]) is not defined in the policy")
    return problems


def config_warnings(cfg: KamuConfig) -> list[str]:
    """Settings that are valid but likely to cause trouble."""
    from kamu.store.state import CHARS_PER_TOKEN

    warnings = []
    g = cfg.gateway
    tools = int(g.max_tool_calls * g.tool_result_max_chars / CHARS_PER_TOKEN)
    worst = cfg.context_max_tokens + tools + cfg.context.reserve_tokens
    if cfg.term.enabled and cfg.term.command_timeout_max + 30 > g.request_timeout:
        warnings.append(
            f"term.command_timeout_max ({cfg.term.command_timeout_max}s) leaves no room in gateway.request_timeout "
            f"({g.request_timeout}s): a long command would end the reply; raise request_timeout"
        )
    if worst > cfg.model.context_window:
        warnings.append(
            f"one turn can need about {worst} tokens (history {cfg.context_max_tokens} + {g.max_tool_calls} tool "
            f"results of up to {g.tool_result_max_chars} characters + {cfg.context.reserve_tokens} for the reply), "
            f"more than model.context_window ({cfg.model.context_window}); lower context.max_tokens, "
            "gateway.max_tool_calls or gateway.tool_result_max_chars"
        )
    return warnings


# --- checks against the machine ------------------------------------------


@dataclass
class HostReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


_FLAG_RE = re.compile(r"(?<![A-Za-z0-9-])(-{1,2}[A-Za-z][A-Za-z0-9-]*)")


def llama_server_flags(binary: str, timeout: float = 30) -> set[str]:
    """Every flag spelling mentioned in ``llama-server --help``."""
    out = subprocess.run([binary, "--help"], capture_output=True, text=True, timeout=timeout, check=False)
    text = out.stdout + out.stderr
    return set(_FLAG_RE.findall(text))


def check_host(cfg: KamuConfig, *, check_binary: bool = True) -> HostReport:
    """Validate config values against the machine: users, groups, files, flags."""
    r = HostReport()
    u = cfg.users
    for name in [u.model, u.gateway] + ([u.operator] if u.operator else []):
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            r.errors.append(f"user {name!r} does not exist")
            continue
        if pw.pw_uid == 0:
            r.errors.append(f"user {name!r} has uid 0")
        if name in (u.model, u.gateway) and pw.pw_shell not in (
            "/usr/sbin/nologin",
            "/sbin/nologin",
            "/bin/false",
            "/usr/bin/false",
        ):
            r.warnings.append(f"user {name!r} has a login shell ({pw.pw_shell})")
    for group in [u.cli_group, u.admin_group, u.app_group, *u.model_groups]:
        try:
            grp.getgrnam(group)
        except KeyError:
            r.errors.append(f"group {group!r} does not exist")
    for g in cfg.firewall.guards:
        for user in g.users:
            name = cfg.resolve_user(user)
            try:
                pwd.getpwnam(name)
            except KeyError:
                r.errors.append(f"firewall guard {g.label!r}: user {name!r} does not exist")
    # Service users must not be in privileged groups.
    privileged = {"sudo", "wheel", "adm", "docker", "lxd", "disk", "shadow", "root"}
    for name in (u.model, u.gateway):
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            continue
        member_of = {gr.gr_name for gr in grp.getgrall() if name in gr.gr_mem}
        bad = member_of & privileged
        if bad:
            r.errors.append(f"user {name!r} is in privileged group(s): {', '.join(sorted(bad))}")
    srv = cfg.model.server
    if srv is not None:
        if not Path(srv.model_file).is_file():
            r.errors.append(f"model file {srv.model_file} not found")
        if not Path(cfg.paths.llama_swap).is_file():
            r.errors.append(f"llama-swap binary {cfg.paths.llama_swap} not found")
        binary = Path(cfg.paths.llama_server)
        if not binary.is_file():
            r.errors.append(f"llama-server binary {binary} not found")
        elif check_binary:
            try:
                known = llama_server_flags(str(binary))
            except (OSError, subprocess.SubprocessError) as e:
                r.warnings.append(f"could not run {binary} --help: {e}")
            else:
                if not known:
                    r.warnings.append(f"{binary} --help listed no flags")
                for a in srv.all_args:
                    if a.startswith("-") and not _looks_numeric(a):
                        flag = a.split("=", 1)[0]
                        if flag not in known:
                            r.errors.append(f"llama-server does not accept {flag} (checked {binary} --help)")
        if check_binary:  # never run model-server binaries from the root helper
            _check_llama_swap(cfg, r)
    if not Path(cfg.paths.policy).is_file():
        r.errors.append(f"policy file {cfg.paths.policy} not found")
    if not Path(cfg.paths.system_prompt).is_file():
        r.warnings.append(f"system prompt {cfg.paths.system_prompt} not found")
    return r


def _check_llama_swap(cfg: KamuConfig, r: HostReport) -> None:
    """Let llama-swap itself validate the config kamu would generate."""
    import tempfile

    from kamu.render.renderer import render_bundle

    binary = Path(cfg.paths.llama_swap)
    if not binary.is_file():
        return  # already reported
    rendered = next((f for f in render_bundle(cfg) if f.kind == "llama-swap"), None)
    if rendered is None:
        return
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", prefix="kamu-check-") as tmp:
        tmp.write(rendered.content)
        tmp.flush()
        try:
            p = subprocess.run(
                [str(binary), "-validate", "-config", tmp.name],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as e:
            r.warnings.append(f"could not run {binary} -validate: {e}")
            return
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip().splitlines()[-1:] or ["no output"]
        r.errors.append(f"llama-swap rejects the generated config: {detail[0][:300]}")


def _looks_numeric(a: str) -> bool:
    try:
        float(a)
    except ValueError:
        return False
    return True
