"""Typed schema for ``kamu.toml``, the single source of truth for a deployment.

Every port, address, user, group, path, unit name, model flag and tool that kamu
or its generated files use comes from here. Values that end up in generated
systemd units, nftables rules or llama-swap config are validated strictly so
that a config value can never inject extra directives or shell syntax.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

# --- reusable constrained types -------------------------------------------

_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,200}\.(service|socket|target|timer)$")
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@+-]*$")
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_.,:=/+@%-]+$")
_SIZE_RE = re.compile(r"^[1-9][0-9]*[KMGT]?$")
_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*=[A-Za-z0-9_.,:=/+@%-]*$")
_TOOLKEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
_CRED_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _check_name(v: str) -> str:
    if not _NAME_RE.fullmatch(v):
        raise ValueError(f"{v!r} is not a valid user or group name (lowercase, max 32 chars)")
    if v == "root":
        raise ValueError("root is not allowed here")
    return v


def _check_path(v: str) -> str:
    if not _SAFE_PATH_RE.fullmatch(v):
        raise ValueError(
            f"{v!r} must be an absolute path using only letters, digits and ._/@+- "
            "(no spaces, quotes or shell characters)"
        )
    parts = PurePosixPath(v).parts
    if ".." in parts or "." in parts:
        raise ValueError(f"{v!r} must not contain '.' or '..' components")
    if v != "/" and v.endswith("/"):
        raise ValueError(f"{v!r} must not end with '/'")
    return v


def _check_unit(v: str) -> str:
    if not _UNIT_RE.fullmatch(v):
        raise ValueError(f"{v!r} is not a valid systemd unit name (e.g. kamu.service)")
    return v


def _check_size(v: str) -> str:
    if not _SIZE_RE.fullmatch(v):
        raise ValueError(f"{v!r} is not a size like 512M or 8G")
    return v


def _check_cred(v: str) -> str:
    if not _CRED_RE.fullmatch(v):
        raise ValueError(f"{v!r} is not a valid credential name")
    return v


Name = Annotated[str, AfterValidator(_check_name)]
SafePath = Annotated[str, AfterValidator(_check_path)]
UnitName = Annotated[str, AfterValidator(_check_unit)]
Size = Annotated[str, AfterValidator(_check_size)]
CredName = Annotated[str, AfterValidator(_check_cred)]
Port = Annotated[int, Field(ge=1, le=65535)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def parse_hostport(v: str) -> tuple[str, int]:
    """Parse ``host:port`` where host is an IPv4 literal or ``[v6]`` literal."""
    if v.startswith("["):
        host, _, rest = v[1:].partition("]")
        if not rest.startswith(":"):
            raise ValueError(f"{v!r} is not [ipv6]:port")
        port_s = rest[1:]
    else:
        host, sep, port_s = v.rpartition(":")
        if not sep:
            raise ValueError(f"{v!r} is not host:port")
    try:
        ipaddress.ip_address(host)
    except ValueError as e:
        raise ValueError(f"{v!r}: host must be an IP address literal, not a name") from e
    if not port_s.isdigit() or not 1 <= int(port_s) <= 65535:
        raise ValueError(f"{v!r}: port must be 1-65535")
    return host, int(port_s)


def _check_hostport(v: str) -> str:
    parse_hostport(v)
    return v


HostPort = Annotated[str, AfterValidator(_check_hostport)]


# --- sections -------------------------------------------------------------


class Deployment(_Model):
    """Free-form label for this deployment, shown in status and the panel."""

    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9 ._-]{1,64}$")] = "kamu"


class Users(_Model):
    """System users and groups. kamu never creates them; deployments do."""

    model: Name = "llm"
    gateway: Name = "agent"
    cli_group: Name = "kamu-cli"
    admin_group: Name = "kamu-admin"
    app_group: Name = "app-api"
    model_groups: tuple[Name, ...] = ("render", "video")
    # The human operator's login user. Firewall guards may refer to it as "@operator".
    operator: Name | None = None

    @model_validator(mode="after")
    def _distinct(self) -> Users:
        if self.model == self.gateway:
            raise ValueError("users.model and users.gateway must be different users")
        groups = [self.cli_group, self.admin_group, self.app_group]
        if len(set(groups)) != len(groups):
            raise ValueError("cli_group, admin_group and app_group must all be different")
        if self.operator in (self.model, self.gateway):
            raise ValueError("users.operator must not be the model or gateway user")
        return self


class Paths(_Model):
    config_dir: SafePath = "/etc/kamu"
    config_file: SafePath = "/etc/kamu/kamu.toml"
    policy: SafePath = "/etc/kamu/policy.toml"
    system_prompt: SafePath = "/etc/kamu/system-prompt.md"
    device_registry: SafePath = "/etc/kamu-app/devices.json"
    state_dir: SafePath = "/var/lib/kamu"
    kamu_bin_dir: SafePath = "/opt/kamu/bin"
    llama_server: SafePath = "/opt/llama.cpp/bin/llama-server"
    llama_swap: SafePath = "/opt/llama-swap/llama-swap"
    model_state_dir: SafePath = "/var/lib/llm"
    llama_swap_config: SafePath = "/etc/kamu/llama-swap.yaml"
    nftables_file: SafePath = "/etc/kamu/nftables-kamu.nft"
    nft: SafePath = "/usr/sbin/nft"
    systemd_dir: SafePath = "/etc/systemd/system"
    template_dir: SafePath | None = None
    credstore: SafePath = "/etc/credstore.encrypted"

    @field_validator("state_dir", "model_state_dir")
    @classmethod
    def _under_var_lib(cls, v: str) -> str:
        # systemd's StateDirectory= is relative to /var/lib.
        if not v.startswith("/var/lib/") or v.count("/") < 3:
            raise ValueError(f"{v!r} must be a directory under /var/lib/")
        return v


class ReservedPort(_Model):
    """A port owned by something else on this machine. kamu never assigns it."""

    port: Port
    owner: Annotated[str, Field(pattern=r"^[A-Za-z0-9 ._():-]{1,64}$")]


class Network(_Model):
    llama_swap_listen: HostPort = "127.0.0.1:5790"
    llama_server_port_start: Port = 5800
    llama_server_port_end: Port = 5809
    reserved: tuple[ReservedPort, ...] = ()

    @field_validator("llama_swap_listen")
    @classmethod
    def _loopback(cls, v: str) -> str:
        host, _ = parse_hostport(v)
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError("llama_swap_listen must be a loopback address")
        return v

    @model_validator(mode="after")
    def _range(self) -> Network:
        if self.llama_server_port_end < self.llama_server_port_start:
            raise ValueError("llama_server_port_end must be >= llama_server_port_start")
        return self

    @property
    def llama_swap_port(self) -> int:
        return parse_hostport(self.llama_swap_listen)[1]

    @property
    def llama_server_ports(self) -> range:
        return range(self.llama_server_port_start, self.llama_server_port_end + 1)


class CliSocket(_Model):
    enabled: bool = False
    path: SafePath = "/run/kamu/cli.sock"
    # Let someone at the machine (in users.cli_group) approve or deny Act calls
    # from kamu-chat, without a signed decision from a phone.
    approvals: bool = False


class Gateway(_Model):
    socket: SafePath = "/run/kamu/gateway.sock"
    socket_mode: Annotated[str, Field(pattern=r"^0[0-7]{3}$")] = "0660"
    cli: CliSocket = CliSocket()
    max_tool_calls: Annotated[int, Field(ge=0, le=64)] = 8
    request_timeout: Annotated[float, Field(gt=0, le=3600)] = 300
    tool_timeout: Annotated[float, Field(gt=0, le=600)] = 30
    tool_result_max_chars: Annotated[int, Field(ge=256, le=1_000_000)] = 12_000
    show_reasoning: bool = False
    log_content: bool = False
    approval_ttl: Annotated[int, Field(ge=30, le=3600)] = 300
    # Seconds a reply waits for the user to decide an approval before going on
    # without it. 0: don't wait (the reply ends; an approved action's result is
    # added to the conversation later).
    approval_wait: Annotated[int, Field(ge=0, le=3600)] = 0
    approval_clock_skew: Annotated[int, Field(ge=5, le=600)] = 120
    toolset: str = "default"
    cli_toolset: str | None = None

    @field_validator("socket_mode")
    @classmethod
    def _no_world(cls, v: str) -> str:
        if int(v, 8) & 0o007:
            raise ValueError("socket_mode must not grant access to 'other'")
        return v

    @model_validator(mode="after")
    def _wait(self) -> Gateway:
        if self.approval_wait > self.approval_ttl:
            raise ValueError("gateway.approval_wait must not be longer than approval_ttl")
        if self.approval_wait >= self.request_timeout:
            raise ValueError("gateway.approval_wait must be shorter than request_timeout")
        return self


def _check_timezone(v: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not re.fullmatch(r"^[A-Za-z][A-Za-z0-9_+/-]{0,63}$", v):
        raise ValueError(f"{v!r} is not a time zone name like 'Europe/Berlin'")
    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown time zone {v!r}") from e
    return v


class Locale(_Model):
    """Where and when the user is, for kamu.current_time, kamu.location and the prompt."""

    # IANA time zone, e.g. "Europe/Berlin". Unset: the machine's time zone.
    timezone: Annotated[str, AfterValidator(_check_timezone)] | None = None
    # Free text the operator chooses, e.g. "Berlin, Germany". Keep it
    # coarse (a city): the model may put it in web searches.
    location: Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")] | None = None
    # Add today's date (and the location, if set) to the system prompt. Day
    # precision only, so the model server's prompt cache stays valid all day.
    date_in_prompt: bool = True


class Memory(_Model):
    """Notes Kamu keeps about the user across conversations (see docs/memory.md).

    Three kinds: ``general`` notes go into every system prompt; ``specific``
    notes are attached to a message when the user's own words match them;
    ``private`` notes are encrypted, shown to the model only as a label, and
    revealed one at a time with ``kamu.recall_private`` after the user approves.
    The model only proposes notes (``kamu.remember``, always Act tier); the user
    manages them with ``/memory`` in kamu-chat or ``kamu-ctl memory``.
    """

    # Most notes kept; adding past this asks the user to forget some first.
    max_items: Annotated[int, Field(ge=1, le=2000)] = 200
    # Longest single note, in characters. Notes are one line each.
    max_chars: Annotated[int, Field(ge=20, le=2000)] = 500
    # Characters of general notes put into every system prompt, newest first.
    # 0: none (the model looks them up with kamu.memory_search).
    prompt_chars: Annotated[int, Field(ge=0, le=20_000)] = 2000
    # Specific notes attached to each message when the user's words match them.
    match_notes: Annotated[int, Field(ge=0, le=20)] = 5
    match_chars: Annotated[int, Field(ge=0, le=10_000)] = 1000
    # Credential holding the key that encrypts private notes (32 random bytes,
    # base64 or hex), for the gateway unit only. Unset: no private notes.
    key_credential: CredName | None = None


class Web(_Model):
    """kamu-web: the only component that reaches the internet (web search and page fetch).

    It runs as its own user with no access to kamu's data, behind a Unix socket
    only the gateway can open. The firewall lets that user reach HTTP(S) on
    public addresses and DNS through the local resolver, and nothing else.
    """

    enabled: bool = False
    user: Name = "web"
    socket: SafePath = "/run/kamu-web/web.sock"
    # Search API. "tavily" works without an account (keyless, rate-limited per IP
    # address); a free key raises the limits. "brave" needs a key. "searxng": your own
    # SearXNG on this machine, no account. "none": fetch only.
    search_provider: Literal["tavily", "brave", "searxng", "none"] = "tavily"
    # Where SearXNG listens: a loopback address of its own (such as 127.0.0.80:8888), since
    # the web unit is let through to that address. Never 127.0.0.1, where other services are.
    searxng_address: HostPort | None = None
    # The API key, as a systemd credential for the web unit only.
    search_credential: CredName | None = None
    max_results: Annotated[int, Field(ge=1, le=20)] = 8
    searches_per_day: Annotated[int, Field(ge=1, le=100_000)] = 200
    fetch_max_bytes: Annotated[int, Field(ge=10_000, le=20_000_000)] = 2_000_000
    fetch_max_chars: Annotated[int, Field(ge=1000, le=200_000)] = 20_000
    fetch_timeout: Annotated[float, Field(gt=0, le=120)] = 15
    # Gateway-side timeout for one call to kamu-web.
    timeout: Annotated[float, Field(gt=0, le=600)] = 30
    # DNS servers kamu-web may query (port 53 only): the machine's resolver.
    dns_servers: tuple[str, ...] = ("127.0.0.53",)

    @model_validator(mode="after")
    def _provider(self) -> Web:
        if self.search_provider == "brave" and not self.search_credential:
            raise ValueError("web.search_provider 'brave' needs web.search_credential (an API key)")
        if self.search_provider == "searxng":
            if self.searxng_address is None:
                raise ValueError("web.search_provider 'searxng' needs web.searxng_address")
            if self.search_credential:
                raise ValueError("web.search_provider 'searxng' takes no web.search_credential")
        if self.searxng_address is not None:
            ip = ipaddress.ip_address(parse_hostport(self.searxng_address)[0])
            if ip.version != 4 or not ip.is_loopback or str(ip) == "127.0.0.1" or str(ip) in self.dns_servers:
                raise ValueError(
                    "web.searxng_address must be a 127.x.x.x address used by nothing else "
                    "(not 127.0.0.1 or a DNS server), such as 127.0.0.80:8888"
                )
        return self

    @property
    def searxng(self) -> tuple[str, int] | None:
        """SearXNG's (address, port), when it is the search provider."""
        if self.search_provider != "searxng" or self.searxng_address is None:
            return None
        return parse_hostport(self.searxng_address)

    @field_validator("dns_servers")
    @classmethod
    def _dns(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            raise ValueError("web.dns_servers needs at least one address")
        for a in v:
            try:
                ipaddress.ip_address(a)
            except ValueError as e:
                raise ValueError(f"web.dns_servers: {a!r} is not an IP address") from e
        return v


# Where the shared folder may not be: system folders, homes (hidden from the
# service by ProtectHome) and anywhere kamu keeps its own files.
_FILES_FORBIDDEN = ("/etc", "/usr", "/boot", "/proc", "/sys", "/dev", "/run", "/home", "/root", "/var/lib", "/opt")


class Files(_Model):
    """kamu-files: a shared folder between the user and Kamu (docs/files.md).

    It runs as its own user, whose only access to the folder is the share
    group, behind a Unix socket only the gateway can open, with no network.
    The gateway has no access to the folder. The folder's contents are
    untrusted data. With ``write``, Kamu can also change files, in change
    sets the user approves one by one.
    """

    enabled: bool = False
    user: Name = "files"
    # The group that owns the folder: the user and the files user are its members.
    group: Name = "kamu-share"
    root: SafePath = "/srv/kamu-share"
    socket: SafePath = "/run/kamu-files/files.sock"
    read_max_bytes: Annotated[int, Field(ge=1000, le=20_000_000)] = 1_000_000
    # Text passed to the model per read; longer files are read in parts.
    read_max_chars: Annotated[int, Field(ge=1000, le=200_000)] = 10_000
    list_max_entries: Annotated[int, Field(ge=10, le=10_000)] = 500
    search_max_results: Annotated[int, Field(ge=1, le=1000)] = 50
    search_max_files: Annotated[int, Field(ge=10, le=100_000)] = 5000
    # Change sets (files.apply_changes, always approved by the user). Off: read-only.
    write: bool = False
    # Largest file Kamu writes, changes per set, the folder's total size, and
    # how long earlier versions of changed and deleted files stay in the trash.
    write_max_bytes: Annotated[int, Field(ge=1000, le=20_000_000)] = 512_000
    max_changes: Annotated[int, Field(ge=1, le=100)] = 20
    max_total_bytes: Annotated[int, Field(ge=1_000_000, le=10_000_000_000_000)] = 1_000_000_000
    trash_days: Annotated[int, Field(ge=1, le=3650)] = 30
    # Gateway-side timeout for one call to kamu-files.
    timeout: Annotated[float, Field(gt=0, le=600)] = 30

    @field_validator("root")
    @classmethod
    def _root(cls, v: str) -> str:
        v = v.rstrip("/") or "/"
        if v.count("/") < 2 or "/." in v:
            raise ValueError("files.root must be a folder at least two levels deep, e.g. /srv/kamu-share")
        for bad in _FILES_FORBIDDEN:
            if v == bad or v.startswith(bad + "/"):
                raise ValueError(f"files.root must not be inside {bad}")
        return v


class Term(_Model):
    """kamu-term: commands in a sandbox, on scratch copies of the shared folder (docs/term.md).

    It runs as its own user under a systemd sandbox: no network, no homes, a
    read-only system, the shared folder read-only, and limits on memory, CPU
    and processes. Every command needs the user's approval. Changes come back
    only as change sets the user approves (needs [files] with write).
    """

    enabled: bool = False
    user: Name = "term"
    socket: SafePath = "/run/kamu-term/term.sock"
    shell: SafePath = "/bin/bash"
    # Seconds a command may run: the default, and the most the model may ask for.
    command_timeout: Annotated[int, Field(ge=1, le=3600)] = 120
    command_timeout_max: Annotated[int, Field(ge=1, le=3600)] = 600
    # Output passed to the model per command (its start and end).
    output_max_chars: Annotated[int, Field(ge=1000, le=200_000)] = 12_000
    # The largest project the workspace copies.
    max_copy_bytes: Annotated[int, Field(ge=1_000_000, le=1_000_000_000_000)] = 2_000_000_000
    # CPU for the whole sandbox, as systemd's CPUQuota (100% is one core).
    cpu_quota: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,4}%$")] = "400%"

    @model_validator(mode="after")
    def _timeouts(self) -> Term:
        if self.command_timeout > self.command_timeout_max:
            raise ValueError("term.command_timeout must not be larger than term.command_timeout_max")
        return self


class Context(_Model):
    max_age_days: Annotated[int, Field(ge=0, le=365)] = 7
    # 0 means: derive from model.context_window minus reserve_tokens.
    max_tokens: Annotated[int, Field(ge=0)] = 0
    reserve_tokens: Annotated[int, Field(ge=256)] = 8192
    max_turns: Annotated[int, Field(ge=1, le=10_000)] = 200
    # Auto-compact: when a conversation's history passes compact_at of
    # max_tokens, the model summarises the oldest exchanges (no tools) after
    # the reply, keeping the newest compact_keep of the budget as they were.
    # The summary replaces them in the prompt; the originals stay stored until
    # they expire. In a tainted conversation the summary is untrusted data.
    compact: bool = True
    compact_at: Annotated[float, Field(ge=0.3, le=0.95)] = 0.8
    compact_keep: Annotated[float, Field(ge=0.05, le=0.8)] = 0.4
    summary_chars: Annotated[int, Field(ge=500, le=40_000)] = 4000

    @model_validator(mode="after")
    def _compact_range(self) -> Context:
        if self.compact_keep >= self.compact_at:
            raise ValueError("context.compact_keep must be smaller than context.compact_at")
        return self


# Flags kamu sets itself. A deployment must not pass them in model.server.args.
MANAGED_FLAGS: frozenset[str] = frozenset(
    {"-m", "--model", "-hf", "-hfr", "--hf-repo", "-hff", "--hf-file", "--port", "--host", "-mu", "--model-url"}
)

# Flags that make llama-server run tools, reach MCP servers or other hosts by
# itself: the model could then act outside kamu's permission engine. Refused.
FORBIDDEN_FLAGS: frozenset[str] = frozenset(
    {
        "--tools",
        "--tools-runtime",
        "-ag",
        "--agent",
        "--ui-agent",
        "--mcp-servers-config",
        "--mcp-servers-json",
        "--ui-mcp-proxy",
        "--webui-mcp-proxy",
        "--ui-mcp-proxy-allow-private-urls",
        "--allow-unauthenticated-tools",
        "--rpc",
        "--props",
        "--slot-save-path",
    }
)
# The same switches, and every other flag, can be set with LLAMA_ARG_* variables.
# Flags belong in args, where kamu checks them.
FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = ("LLAMA_ARG_", "LD_")
FORBIDDEN_ENV: frozenset[str] = frozenset({"PATH", "HOME"})


class ModelServer(_Model):
    """Present when kamu should render llama-swap config and the model unit."""

    model_file: SafePath
    args: tuple[str, ...] = ()
    # Appended after args: explicit "off" switches for llama-server's own tools,
    # in case a default ever changes. Set to [] for builds that lack these flags.
    hardening_args: tuple[str, ...] = ("--no-agent", "--no-ui-mcp-proxy")
    env: tuple[str, ...] = ()
    ttl: Annotated[int, Field(ge=0)] = 600
    health_check_timeout: Annotated[int, Field(ge=15, le=3600)] = 300
    log_level: Literal["debug", "info", "warn", "error"] = "info"

    @field_validator("args", "hardening_args")
    @classmethod
    def _args(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for a in v:
            if not _SAFE_ARG_RE.fullmatch(a):
                raise ValueError(
                    f"model.server.args: {a!r} contains characters that are not allowed "
                    "(letters, digits and _.,:=/+@%- only)"
                )
        return v

    @field_validator("env")
    @classmethod
    def _env(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for e in v:
            if not _ENV_RE.fullmatch(e):
                raise ValueError(f"model.server.env: {e!r} must look like NAME=value with safe characters")
            name = e.split("=", 1)[0]
            if name in FORBIDDEN_ENV or name.startswith(FORBIDDEN_ENV_PREFIXES):
                raise ValueError(
                    f"model.server.env: {name} may not be set here (llama-server flags go in model.server.args)"
                )
        return v

    @model_validator(mode="after")
    def _managed(self) -> ModelServer:
        for a in (*self.args, *self.hardening_args):
            flag = a.split("=", 1)[0]
            if flag in MANAGED_FLAGS:
                raise ValueError(
                    f"model.server.args must not contain {flag}: kamu sets the model path, host and port itself"
                )
            if flag in FORBIDDEN_FLAGS:
                raise ValueError(
                    f"model.server.args must not contain {flag}: it lets llama-server run tools or reach other "
                    "hosts by itself, outside kamu's permission engine"
                )
        return self

    @property
    def all_args(self) -> tuple[str, ...]:
        return (*self.args, *self.hardening_args)


class ModelCfg(_Model):
    backend: Literal["openai", "llama-swap"] = "llama-swap"
    # "/" and ":" as in "org/model" and "llama3:8b"; nothing that could break out of the quoted YAML key.
    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")] = "default"
    # Defaults to http://<network.llama_swap_listen> for the llama-swap backend.
    base_url: str | None = None
    context_window: Annotated[int, Field(ge=512)] = 8192
    api_key_credential: CredName | None = None
    request_params: dict[str, str | int | float | bool] = Field(default_factory=dict)
    connect_timeout: Annotated[float, Field(gt=0)] = 10
    server: ModelServer | None = None

    @field_validator("base_url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("model.base_url must be an http(s) URL")
        if u.username or u.password:
            raise ValueError("model.base_url must not contain credentials; use api_key_credential")
        return v.rstrip("/")


class McpServer(_Model):
    name: Annotated[str, Field(pattern=_TOOLKEY_RE.pattern)]
    transport: Literal["http", "stdio"] = "http"
    url: str | None = None
    # Connect over this Unix socket instead of TCP (url still names the path, e.g. http://localhost/mcp).
    uds: SafePath | None = None
    command: tuple[str, ...] = ()
    bearer_credential: CredName | None = None
    timeout: Annotated[float, Field(gt=0, le=600)] = 20
    # How long one tool call may take, instead of gateway.tool_timeout (e.g. kamu-term's commands).
    call_timeout: Annotated[float, Field(gt=0, le=7200)] | None = None
    # Output from this server is untrusted data unless explicitly marked trusted.
    untrusted: bool = True
    # Report this server's health in status under this key, using status_tool.
    status_key: Annotated[str, Field(pattern=_TOOLKEY_RE.pattern)] | None = None
    status_tool: str | None = None
    status_cache_seconds: Annotated[int, Field(ge=1, le=3600)] = 60
    allow_remote: bool = False

    @model_validator(mode="after")
    def _transport(self) -> McpServer:
        if self.transport == "http":
            if not self.url:
                raise ValueError(f"mcp server {self.name!r}: transport 'http' needs url")
            u = urlsplit(self.url)
            if u.scheme not in ("http", "https") or not u.hostname:
                raise ValueError(f"mcp server {self.name!r}: url must be http(s)")
            if u.username or u.password:
                raise ValueError(f"mcp server {self.name!r}: url must not contain credentials")
            if self.uds is not None:
                if self.allow_remote:
                    raise ValueError(f"mcp server {self.name!r}: allow_remote makes no sense with uds")
            elif not self.allow_remote:
                try:
                    loopback = ipaddress.ip_address(u.hostname).is_loopback
                except ValueError:
                    loopback = u.hostname == "localhost"
                if not loopback:
                    raise ValueError(
                        f"mcp server {self.name!r}: url is not loopback; set allow_remote = true if intended"
                    )
            if self.command:
                raise ValueError(f"mcp server {self.name!r}: command is only for transport 'stdio'")
        else:
            if not self.command:
                raise ValueError(f"mcp server {self.name!r}: transport 'stdio' needs command")
            if self.url or self.uds:
                raise ValueError(f"mcp server {self.name!r}: url and uds are only for transport 'http'")
        if (self.status_key is None) != (self.status_tool is None):
            raise ValueError(f"mcp server {self.name!r}: set both status_key and status_tool, or neither")
        return self

    @property
    def port(self) -> int | None:
        if not self.url or self.uds:
            return None
        u = urlsplit(self.url)
        return u.port or (443 if u.scheme == "https" else 80)


class Container(_Model):
    """A container to show in the panel (read-only)."""

    engine: Literal["docker", "podman"] = "docker"
    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
    label: str | None = None


class Services(_Model):
    gateway_unit: UnitName = "kamu.service"
    gateway_socket_unit: UnitName = "kamu.socket"
    cli_socket_unit: UnitName = "kamu-cli.socket"
    model_unit: UnitName = "kamu-llm.service"
    helper_unit: UnitName = "kamu-helper.service"
    helper_admin_socket_unit: UnitName = "kamu-helper-admin.socket"
    helper_app_socket_unit: UnitName = "kamu-helper-app.socket"
    firewall_unit: UnitName = "kamu-firewall.service"
    web_unit: UnitName = "kamu-web.service"
    web_socket_unit: UnitName = "kamu-web.socket"
    files_unit: UnitName = "kamu-files.service"
    files_socket_unit: UnitName = "kamu-files.socket"
    term_unit: UnitName = "kamu-term.service"
    term_socket_unit: UnitName = "kamu-term.socket"
    # Extra units to show in the panel (e.g. a companion app's API service).
    watch: tuple[UnitName, ...] = ()
    containers: tuple[Container, ...] = ()
    # Units the operator may restart from the panel / helper.
    restartable: tuple[UnitName, ...] = ("kamu.service", "kamu-llm.service")
    # Units a paired app may restart (with a signed request). Must be a subset of
    # restartable and of {gateway_unit, model_unit}.
    app_restartable: tuple[UnitName, ...] = ("kamu.service", "kamu-llm.service")

    @model_validator(mode="after")
    def _subsets(self) -> Services:
        own = {
            self.gateway_unit,
            self.model_unit,
            self.firewall_unit,
            self.web_unit,
            self.files_unit,
            self.term_unit,
            *self.watch,
        }
        for u in self.restartable:
            if u not in own:
                raise ValueError(f"services.restartable: {u} is not one of kamu's units or services.watch")
            if u == self.helper_unit:
                raise ValueError("the helper cannot restart itself")
        for u in self.app_restartable:
            if u not in self.restartable:
                raise ValueError(f"services.app_restartable: {u} must also be in services.restartable")
            if u not in (self.gateway_unit, self.model_unit):
                raise ValueError("services.app_restartable may only contain the gateway and model units")
        return self


class FirewallGuard(_Model):
    """Only the listed users may open new TCP connections to this port from this machine."""

    port: Port
    # User names, or "@operator", "@gateway", "@model" for the users in [users].
    users: tuple[str, ...]
    label: Annotated[str, Field(pattern=r"^[A-Za-z0-9 ._():-]{1,64}$")]

    @field_validator("users")
    @classmethod
    def _users(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            raise ValueError("a guard must allow at least one user")
        for u in v:
            if u in ("@operator", "@gateway", "@model"):
                continue
            _check_name(u)
        return v


class Firewall(_Model):
    enabled: bool = True
    table: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")] = "kamu"
    allow_root: bool = True
    # Rules for llama-swap and llama-server ports are generated automatically.
    guards: tuple[FirewallGuard, ...] = ()


class UnitLimits(_Model):
    memory_max: Size | None = None
    memory_high: Size | None = None
    tasks_max: Annotated[int, Field(ge=16)] | None = None


class ModelUnit(UnitLimits):
    device_allow: tuple[str, ...] = ("/dev/kfd rw", "char-drm rw")
    # GPU runtimes JIT-compile kernels/shaders into executable memory.
    memory_deny_write_execute: bool = False

    @field_validator("device_allow")
    @classmethod
    def _dev(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for d in v:
            if not re.fullmatch(r"(/dev/[A-Za-z0-9/_-]+|char-[a-z0-9_-]+|block-[a-z0-9_-]+) [rwm]{1,3}", d):
                raise ValueError(f"units.model.device_allow: {d!r} is not '<device> <rwm>'")
        return v


class Units(_Model):
    gateway: UnitLimits = UnitLimits(memory_max="1G", tasks_max=256)
    model: ModelUnit = ModelUnit()
    helper: UnitLimits = UnitLimits(memory_max="256M", tasks_max=64)
    web: UnitLimits = UnitLimits(memory_max="512M", tasks_max=64)
    files: UnitLimits = UnitLimits(memory_max="512M", tasks_max=32)
    term: UnitLimits = UnitLimits(memory_max="4G", tasks_max=512)


class Helper(_Model):
    admin_socket: SafePath = "/run/kamu-helper/admin.sock"
    app_socket: SafePath = "/run/kamu-helper/app.sock"
    app_enabled: bool = False
    request_window: Annotated[int, Field(ge=10, le=600)] = 60
    systemctl: SafePath = "/usr/bin/systemctl"
    journalctl: SafePath = "/usr/bin/journalctl"
    journal_lines_max: Annotated[int, Field(ge=10, le=5000)] = 500


class KamuConfig(_Model):
    deployment: Deployment = Deployment()
    users: Users = Users()
    paths: Paths = Paths()
    network: Network = Network()
    gateway: Gateway = Gateway()
    context: Context = Context()
    locale: Locale = Locale()
    memory: Memory = Memory()
    web: Web = Web()
    files: Files = Files()
    term: Term = Term()
    model: ModelCfg = ModelCfg()
    mcp: tuple[McpServer, ...] = ()
    services: Services = Services()
    firewall: Firewall = Firewall()
    units: Units = Units()
    helper: Helper = Helper()

    @model_validator(mode="after")
    def _cross(self) -> KamuConfig:
        names = [m.name for m in self.mcp]
        if len(set(names)) != len(names):
            raise ValueError("mcp server names must be unique")
        if "kamu" in names:
            raise ValueError("'kamu' is reserved for built-in tools")
        if self.web.enabled and "web" in names:
            raise ValueError("'web' is the name of kamu-web's tools while [web] is enabled; rename the mcp server")
        if self.term.enabled and "term" in names:
            raise ValueError("'term' is the name of kamu-term's tools while [term] is enabled; rename the mcp server")
        if self.files.enabled and "files" in names:
            raise ValueError("'files' is the name of kamu-files' tools while [files] is enabled; rename the mcp server")
        keys = [m.status_key for m in self.mcp if m.status_key]
        if len(set(keys)) != len(keys):
            raise ValueError("mcp status_key values must be unique")
        for key in keys:
            if key in ("model", "tools", "servers"):
                raise ValueError(f"mcp status_key {key!r} clashes with a built-in status field")
        self._check_ports()
        self._check_guards()
        if self.model.backend == "llama-swap" and self.model.server is None and self.model.base_url is None:
            # Not an error: the operator may run llama-swap themselves at llama_swap_listen.
            pass
        sockets = {
            self.gateway.socket,
            self.gateway.cli.path,
            self.helper.admin_socket,
            self.helper.app_socket,
            self.web.socket,
            self.files.socket,
            self.term.socket,
        }
        if len(sockets) != 7:
            raise ValueError("gateway, cli, helper, web, files and term socket paths must all be different")
        if self.web.enabled:
            u = self.users
            if self.web.user in (u.model, u.gateway, u.operator):
                raise ValueError("web.user must be its own user, not the model, gateway or operator user")
        if self.files.enabled:
            u = self.users
            if self.files.user in (u.model, u.gateway, u.operator) or (
                self.web.enabled and self.files.user == self.web.user
            ):
                raise ValueError("files.user must be its own user, not the model, gateway, operator or web user")
            groups = (u.cli_group, u.admin_group, u.app_group, u.gateway, u.model, *u.model_groups)
            if self.files.group in groups:
                raise ValueError("files.group must be its own group, not one of kamu's other groups")
            p = self.paths
            for own in (p.config_dir, p.state_dir, p.model_state_dir, p.kamu_bin_dir, p.credstore):
                if own == self.files.root or own.startswith(self.files.root + "/"):
                    raise ValueError(f"files.root must not contain kamu's own {own}")
        if self.term.enabled:
            if not self.files.enabled:
                raise ValueError("[term] works on the shared folder: enable [files] too")
            u = self.users
            others = {u.model, u.gateway, u.operator, self.files.user, self.web.user if self.web.enabled else None}
            if self.term.user in others:
                raise ValueError("term.user must be its own user, not the model, gateway, operator, web or files user")
        return self

    def _check_ports(self) -> None:
        net = self.network
        own: dict[int, str] = {net.llama_swap_port: "network.llama_swap_listen"}
        for p in net.llama_server_ports:
            if p in own:
                raise ValueError(f"port {p}: llama_swap_listen is inside the llama-server port range")
            own[p] = "network.llama_server_port range"
        reserved = {r.port: r.owner for r in net.reserved}
        for p, what in own.items():
            if p in reserved:
                raise ValueError(f"port {p} ({what}) is reserved for {reserved[p]}")
        for m in self.mcp:
            if m.port is not None and m.port in own and m.allow_remote is False:
                raise ValueError(f"mcp server {m.name!r} uses port {m.port}, which kamu assigns to {own[m.port]}")
        ports_in_use = set(own)
        for g in self.firewall.guards:
            if g.port in ports_in_use:
                raise ValueError(
                    f"firewall guard {g.label!r}: port {g.port} is one of kamu's own ports; "
                    "rules for those are generated automatically"
                )
        guard_ports = [g.port for g in self.firewall.guards]
        if len(set(guard_ports)) != len(guard_ports):
            raise ValueError("each firewall guard port may appear only once")

    def _check_guards(self) -> None:
        for g in self.firewall.guards:
            if "@operator" in g.users and self.users.operator is None:
                raise ValueError(f"firewall guard {g.label!r} uses @operator but users.operator is not set")

    # -- derived values ----------------------------------------------------

    def resolve_user(self, u: str) -> str:
        if u == "@operator":
            assert self.users.operator is not None
            return self.users.operator
        if u == "@gateway":
            return self.users.gateway
        if u == "@model":
            return self.users.model
        return u

    @property
    def web_mcp(self) -> McpServer | None:
        """kamu-web as an MCP server for the gateway, when [web] is enabled."""
        if not self.web.enabled:
            return None
        return McpServer(
            name="web",
            transport="http",
            url="http://localhost/mcp",
            uds=self.web.socket,
            timeout=self.web.timeout,
            untrusted=True,
        )

    @property
    def files_mcp(self) -> McpServer | None:
        """kamu-files as an MCP server for the gateway, when [files] is enabled."""
        if not self.files.enabled:
            return None
        return McpServer(
            name="files",
            transport="http",
            url="http://localhost/mcp",
            uds=self.files.socket,
            timeout=self.files.timeout,
            untrusted=True,
        )

    @property
    def term_mcp(self) -> McpServer | None:
        """kamu-term as an MCP server for the gateway, when [term] is enabled."""
        if not self.term.enabled:
            return None
        return McpServer(
            name="term",
            transport="http",
            url="http://localhost/mcp",
            uds=self.term.socket,
            timeout=min(600, self.term.command_timeout_max + 30),
            call_timeout=self.term.command_timeout_max + 30,
            untrusted=True,
        )

    @property
    def mcp_servers(self) -> tuple[McpServer, ...]:
        """Every MCP server the gateway talks to: [[mcp]] plus kamu-web, kamu-files and kamu-term."""
        own = tuple(x for x in (self.web_mcp, self.files_mcp, self.term_mcp) if x is not None)
        return (*self.mcp, *own)

    @property
    def model_base_url(self) -> str:
        if self.model.base_url:
            return self.model.base_url
        host, port = parse_hostport(self.network.llama_swap_listen)
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{port}"

    @property
    def context_max_tokens(self) -> int:
        if self.context.max_tokens:
            return self.context.max_tokens
        return max(512, self.model.context_window - self.context.reserve_tokens)

    @property
    def all_units(self) -> tuple[str, ...]:
        s = self.services
        units = [s.gateway_unit, s.gateway_socket_unit]
        if self.gateway.cli.enabled:
            units.append(s.cli_socket_unit)
        if self.model.server is not None:
            units.append(s.model_unit)
        units += [s.helper_unit, s.helper_admin_socket_unit]
        if self.helper.app_enabled:
            units.append(s.helper_app_socket_unit)
        if self.firewall.enabled:
            units.append(s.firewall_unit)
        if self.web.enabled:
            units += [s.web_socket_unit, s.web_unit]
        if self.files.enabled:
            units += [s.files_socket_unit, s.files_unit]
        if self.term.enabled:
            units += [s.term_socket_unit, s.term_unit]
        return tuple(units)
