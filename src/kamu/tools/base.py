"""Tool specs, results and the provider interface."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from kamu.config.policy import model_name


@dataclass(frozen=True)
class ToolSpec:
    server: str
    name: str
    description: str
    parameters: dict[str, Any]
    untrusted: bool
    kind: Literal["mcp", "builtin"]

    @property
    def qualified(self) -> str:
        return f"{self.server}.{self.name}"

    @property
    def model_name(self) -> str:
        return model_name(self.qualified)

    def openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.model_name,
                "description": self.description[:1024],
                "parameters": self.parameters or {"type": "object", "properties": {}},
            },
        }


@dataclass
class ToolResult:
    ok: bool
    text: str
    structured: Any = None
    error_code: str | None = None
    # The result holds the user's private data even though the tool's policy
    # rule isn't marked private (a private memory note). Built-in tools only.
    private: bool = False
    # Used for this reply only: never stored in history or the audit log
    # (a revealed private note). Built-in tools only.
    ephemeral: bool = False


@dataclass
class ServerHealth:
    state: Literal["ok", "degraded", "error", "unknown"] = "unknown"
    checked_at: float | None = None
    detail: str | None = None
    offered: list[str] = field(default_factory=list)


class ToolProvider(Protocol):
    name: str
    untrusted: bool

    async def list_tools(self) -> list[ToolSpec]: ...

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float) -> ToolResult: ...
