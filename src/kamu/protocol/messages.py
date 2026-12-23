"""Socket protocol messages. The normative description is docs/protocol.md.

Newline-delimited JSON. Every message is an object with a ``type`` field.
Receivers ignore unknown fields; senders always include required fields.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

MAX_LINE_BYTES = 1 << 20  # 1 MiB

Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]


class _In(BaseModel):
    # Inbound: ignore unknown fields (forward compatible), but strict types.
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---- client -> kamu ---------------------------------------------------------


class UserMessage(_In):
    type: Literal["user_message"]
    conversation_id: Id
    message_id: Id
    device_id: Id
    text: Annotated[str, Field(min_length=1, max_length=100_000)]


class ApprovalDecision(_In):
    type: Literal["approval_decision"]
    approval_id: Id
    device_id: Id
    decision: Literal["approve", "deny"]
    action_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    timestamp: Annotated[int, Field(ge=0)]
    signature: Annotated[str, Field(max_length=200)]


class Stop(_In):
    type: Literal["stop"]
    device_id: Id


class StatusRequest(_In):
    type: Literal["status_request"]


class ModelLoad(_In):
    type: Literal["model_load"]
    device_id: Id


class ModelUnload(_In):
    type: Literal["model_unload"]
    device_id: Id


class SystemRequest(_In):
    type: Literal["system_request"]


# CLI socket only.
class Resume(_In):
    type: Literal["resume"]


class AuditRequest(_In):
    type: Literal["audit_request"]
    since: Annotated[int, Field(ge=0)] | None = None
    limit: Annotated[int, Field(ge=1, le=1000)] = 50


class LocalApproval(_In):
    """An Act decision from someone at the machine (CLI socket only, and only if
    ``gateway.cli.approvals`` is on). ``action_hash`` binds it to the exact action shown."""

    type: Literal["local_approval"]
    approval_id: Id
    decision: Literal["approve", "deny"]
    action_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class MemoryRequest(_In):
    """Read or change the notes Kamu keeps (CLI socket only: someone at the machine).

    ``list``; ``add`` (``text``, optional ``kind``, ``topic``, ``label``);
    ``edit`` (``id``, ``text``); ``move`` (``id``, ``kind``, optional ``topic``
    or ``label``); ``forget`` (``id``); ``show`` (``id``: a private note's
    text). Always answered with ``memories``, or ``error``.
    """

    type: Literal["memory"]
    op: Literal["list", "add", "edit", "move", "forget", "show"]
    id: Annotated[int, Field(ge=1)] | None = None
    text: Annotated[str, Field(min_length=1, max_length=5000)] | None = None
    kind: Literal["general", "specific", "private"] | None = None
    topic: Annotated[str, Field(max_length=200)] | None = None
    label: Annotated[str, Field(max_length=200)] | None = None


class Compact(_In):
    """Summarise the older part of a conversation now (``/compact``). CLI socket only."""

    type: Literal["compact"]
    conversation_id: Id


class ContextRequest(_In):
    """What the next request to the model will carry (``/context``). CLI socket only.
    ``full``: with the text itself, not only the sizes."""

    type: Literal["context_request"]
    conversation_id: Id
    full: bool = False


class Cancel(_In):
    """Cancel the in-flight reply for a message (e.g. Ctrl-C in kamu-chat)."""

    type: Literal["cancel"]
    message_id: Id


Inbound = Annotated[
    UserMessage
    | ApprovalDecision
    | Stop
    | StatusRequest
    | ModelLoad
    | ModelUnload
    | SystemRequest
    | Resume
    | AuditRequest
    | LocalApproval
    | MemoryRequest
    | Compact
    | ContextRequest
    | Cancel,
    Field(discriminator="type"),
]
INBOUND: TypeAdapter[Inbound] = TypeAdapter(Inbound)

APP_TYPES = frozenset(
    {
        "user_message",
        "approval_decision",
        "stop",
        "status_request",
        "model_load",
        "model_unload",
        "system_request",
        "cancel",
    }
)
CLI_ONLY_TYPES = frozenset({"resume", "audit_request", "local_approval", "memory", "compact", "context_request"})


# ---- kamu -> client ---------------------------------------------------------

ModelState = Literal["asleep", "waking", "ready", "unknown"]
Health = Literal["ok", "degraded", "error", "unknown"]


class ToolsStatus(_Out):
    stopped: bool
    # Per qualified tool name.
    health: dict[str, Health]
    # Per MCP server name.
    servers: dict[str, Health]
    warnings: tuple[str, ...] = ()


class ServerSummary(_Out):
    """A configured MCP server's status-tool result, reported under its status_key."""

    state: Health
    checked_at: int | None = None
    summary: Any = None


class Status(BaseModel):
    """``status``. Extra keys are the configured status keys (e.g. a mail server)."""

    model_config = ConfigDict(extra="allow", frozen=True)

    type: Literal["status"] = "status"
    model: ModelState
    tools: ToolsStatus


class System(_Out):
    type: Literal["system"] = "system"
    services: list[dict[str, Any]]
    ports: list[dict[str, Any]]
    users: list[dict[str, Any]]
    model_detail: dict[str, Any]
    config_ok: bool
    versions: dict[str, str]


class Token(_Out):
    type: Literal["token"] = "token"
    message_id: str
    text: str


class Reasoning(_Out):
    """Only sent when gateway.show_reasoning is on."""

    type: Literal["reasoning"] = "reasoning"
    message_id: str
    text: str


class ContextUsage(_Out):
    """Estimated tokens of stored context the next request will carry, against
    ``context.max_tokens``. Past the limit the oldest exchanges are left out."""

    used: int
    limit: int


class MessageDone(_Out):
    type: Literal["message_done"] = "message_done"
    message_id: str
    conversation_id: str
    context: ContextUsage | None = None


class Session(_Out):
    """Sent once to each CLI-socket client when it connects."""

    type: Literal["session"] = "session"
    version: str
    model_id: str
    context_limit: int
    context_window: int
    local_approvals: bool


class ToolEvent(_Out):
    """Tool activity for one request, sent to the client that made it.

    ``phase``: ``run`` (about to run), ``done`` (finished; see ``ok``),
    ``refused``, ``draft`` (shown as a draft card) or ``approval`` (waiting
    for a decision). ``args`` is a short JSON preview written by the model.
    """

    type: Literal["tool"] = "tool"
    message_id: str
    tool: str
    phase: Literal["run", "done", "refused", "draft", "approval"]
    ok: bool | None = None
    args: str | None = None
    detail: str | None = None


class ApprovalRequest(_Out):
    type: Literal["approval_request"] = "approval_request"
    approval_id: str
    summary: str
    action: dict[str, Any]
    tier: Literal["act", "draft"]
    expires_at: int
    conversation_id: str | None = None
    message_id: str | None = None
    # True if untrusted content was in the conversation when this was produced.
    tainted: bool = False


class Notify(_Out):
    type: Literal["notify"] = "notify"
    kind: str
    ref_id: str | None = None


class Error(_Out):
    type: Literal["error"] = "error"
    code: str
    message_id: str | None = None
    detail: str | None = None


class Audit(_Out):
    type: Literal["audit"] = "audit"
    events: list[dict[str, Any]]
    head: str | None = None


class MemoryNote(_Out):
    id: int
    kind: Literal["general", "specific", "private"]
    # None for private notes: their text is only sent in answer to ``show``.
    text: str | None
    topic: str | None = None
    label: str | None = None
    source: Literal["user", "kamu"]
    created: int


class Memories(_Out):
    """CLI socket only: every note, oldest first, after a ``memory`` request.
    ``changed`` names the note the request added or changed, if any;
    ``revealed`` is the text of the private note asked for with ``show``."""

    type: Literal["memories"] = "memories"
    op: str
    notes: list[MemoryNote]
    changed: int | None = None
    detail: str | None = None
    revealed: str | None = None


class ContextPart(_Out):
    """One part of a request: its estimated tokens, how many items it has (tools,
    messages) and, if asked for, its text."""

    name: Literal["instructions", "summary", "notes", "date", "tools", "user", "assistant", "tool"]
    tokens: int
    count: int | None = None
    text: str | None = None


class ContextMessage(_Out):
    role: str
    text: str


class ContextView(_Out):
    """CLI socket only: what the next request to the model carries before the new
    message. ``used`` and ``limit`` as in ``message_done``. ``left_out``: stored
    messages that no longer fit and are not sent. ``messages`` (with ``full``):
    the conversation, oldest first; private notes were never stored in it."""

    type: Literal["context"] = "context"
    conversation_id: str
    used: int
    limit: int
    left_out: int = 0
    parts: list[ContextPart]
    messages: list[ContextMessage] | None = None


Outbound = (
    Status
    | System
    | Session
    | Token
    | Reasoning
    | ToolEvent
    | MessageDone
    | ApprovalRequest
    | Notify
    | Error
    | Audit
    | Memories
    | ContextView
)


def encode(msg: BaseModel) -> bytes:
    return msg.model_dump_json(exclude_none=True).encode("utf-8") + b"\n"


class ErrorCode:
    BAD_REQUEST = "bad_request"
    FORBIDDEN = "forbidden"
    TOO_LARGE = "too_large"
    BUSY = "busy"
    MODEL_UNAVAILABLE = "model_unavailable"
    TIMEOUT = "timeout"
    TOOL_CAP = "tool_call_cap"
    STOPPED = "tools_stopped"
    APPROVAL_REJECTED = "approval_rejected"
    INTERNAL = "internal"
    CANCELLED = "cancelled"
    CONTEXT_FULL = "context_full"
    UNSUPPORTED = "unsupported"
