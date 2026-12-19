"""Model backend interface and stream events."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

ModelState = Literal["asleep", "waking", "ready", "unknown"]


class ModelError(Exception):
    """The model endpoint failed or returned something unusable."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class Unsupported(Exception):
    """The backend can't do this (e.g. unload on a plain OpenAI endpoint)."""


@dataclass
class ToolCallDelta:
    index: int
    id: str | None = None
    name: str | None = None
    arguments: str = ""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text from the model, possibly malformed


@dataclass
class Text:
    text: str


@dataclass
class Reasoning:
    text: str


@dataclass
class Finished:
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    tokens_per_second: float | None = None


Event = Text | Reasoning | Finished


class ModelBackend(Protocol):
    supports_lifecycle: bool

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[Event]: ...

    async def state(self) -> ModelState: ...

    async def load(self) -> None: ...

    async def unload(self) -> None: ...

    async def aclose(self) -> None: ...
