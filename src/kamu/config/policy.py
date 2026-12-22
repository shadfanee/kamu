"""The policy file: which tools exist for the model, and at which tier.

The policy is an allowlist. A tool without an entry is Never: it is not offered
to the model and calls to it are refused, even if the model invents the name.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_QUALIFIED_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}\.[A-Za-z0-9_-]{1,64}$")


class Tier(StrEnum):
    READ = "read"
    DRAFT = "draft"
    ACT = "act"
    NEVER = "never"


_ARG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class ToolRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tier: Tier
    # Optional override of gateway.tool_result_max_chars for this tool.
    max_result_chars: Annotated[int, Field(ge=256, le=1_000_000)] | None = None
    # The tool returns the user's private data (mail, files...). Once a
    # conversation has some, every egress tool needs approval (sticky).
    private: bool = False
    # Calling the tool sends its arguments off this machine (a web search, a
    # page fetch). Read-tier egress tools ask first in a private conversation.
    egress: bool = False
    # Egress tools only: the argument holding a URL. The call runs without
    # asking only if that exact URL came from the user or from an earlier egress
    # tool's result; any other URL (one the model made up) needs approval.
    url_argument: str | None = None

    @model_validator(mode="after")
    def _egress(self) -> ToolRule:
        if self.url_argument is not None:
            if not self.egress:
                raise ValueError("url_argument is only for egress tools (set egress = true)")
            if not _ARG_RE.fullmatch(self.url_argument):
                raise ValueError(f"url_argument {self.url_argument!r} is not a valid argument name")
        if self.egress and self.tier is Tier.DRAFT:
            raise ValueError("a Draft-tier tool cannot be egress")
        return self


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = 1
    # Keys are qualified tool names: "<server>.<tool>", or "kamu.<tool>" for built-ins.
    tools: dict[str, ToolRule] = Field(default_factory=dict)
    # Named sets of tools offered per request. "default" is used unless the
    # socket or request names another. If no toolsets are defined, "default"
    # is every non-never tool in the policy.
    toolsets: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    @field_validator("version")
    @classmethod
    def _version(cls, v: int) -> int:
        if v != 1:
            raise ValueError("only policy version 1 is supported")
        return v

    @field_validator("tools")
    @classmethod
    def _names(cls, v: dict[str, ToolRule]) -> dict[str, ToolRule]:
        for name in v:
            if not _QUALIFIED_RE.fullmatch(name):
                raise ValueError(f"tool {name!r} must be a qualified name like 'server.tool_name'")
            if len(model_name(name)) > 64:
                raise ValueError(f"tool {name!r}: the name offered to the model would exceed 64 characters")
        return v

    @model_validator(mode="after")
    def _toolsets(self) -> Policy:
        for ts, members in self.toolsets.items():
            if not re.fullmatch(r"^[a-z][a-z0-9_-]{0,31}$", ts):
                raise ValueError(f"toolset name {ts!r} is not valid")
            for m in members:
                rule = self.tools.get(m)
                if rule is None:
                    raise ValueError(f"toolset {ts!r} lists {m!r}, which has no policy entry")
                if rule.tier is Tier.NEVER:
                    raise ValueError(f"toolset {ts!r} lists {m!r}, which is Never")
        return self

    def rule(self, qualified: str) -> ToolRule | None:
        return self.tools.get(qualified)

    def tier_of(self, qualified: str) -> Tier:
        rule = self.tools.get(qualified)
        return Tier.NEVER if rule is None else rule.tier

    def toolset(self, name: str) -> tuple[str, ...]:
        if self.toolsets:
            return self.toolsets.get(name, ())
        if name != "default":
            return ()
        return tuple(n for n, r in self.tools.items() if r.tier is not Tier.NEVER)


def model_name(qualified: str) -> str:
    """The function name shown to the model for a qualified tool name."""
    server, _, tool = qualified.partition(".")
    return f"{server}__{tool}"


def qualified_name(model_fn: str) -> str | None:
    """Inverse of :func:`model_name`; ``None`` if it isn't shaped like one."""
    server, sep, tool = model_fn.partition("__")
    if not sep or not server or not tool:
        return None
    q = f"{server}.{tool}"
    return q if _QUALIFIED_RE.fullmatch(q) else None
