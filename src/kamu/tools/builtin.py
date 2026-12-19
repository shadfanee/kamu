"""Built-in tools (server name "kamu"). They never reach outside the gateway."""

from __future__ import annotations

from typing import Any

from kamu.tools.base import ToolResult, ToolSpec

DRAFT_REPLY = ToolSpec(
    server="kamu",
    name="draft_reply",
    description=(
        "Write a draft reply or message for the user to review. The draft is shown to the user "
        "as a card; it is NOT sent. Use this whenever the user asks you to draft, write or reply."
    ),
    parameters={
        "type": "object",
        "properties": {
            "to": {"type": "string", "maxLength": 500, "description": "Recipient(s), as the user would write them"},
            "subject": {"type": "string", "maxLength": 500},
            "body": {"type": "string", "minLength": 1, "maxLength": 20000},
            "in_reply_to": {
                "type": "string",
                "maxLength": 200,
                "description": "Id of the message being answered, if any",
            },
        },
        "required": ["body"],
        "additionalProperties": False,
    },
    untrusted=False,
    kind="builtin",
)


class BuiltinProvider:
    """Built-in tools. ``draft_reply`` only returns text; the gateway turns it into a card."""

    name = "kamu"
    untrusted = False

    async def list_tools(self) -> list[ToolSpec]:
        return [DRAFT_REPLY]

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float) -> ToolResult:
        if tool == "draft_reply":
            return ToolResult(True, "The draft was shown to the user as a card. It has not been sent.")
        return ToolResult(False, "unknown built-in tool", error_code="unknown_tool")


def draft_summary(args: dict[str, Any]) -> str:
    to = str(args.get("to") or "").strip()
    subject = str(args.get("subject") or "").strip()
    if to and subject:
        return f"Draft to {to[:80]}: {subject[:120]}"
    if to:
        return f"Draft to {to[:80]}"
    if subject:
        return f"Draft: {subject[:120]}"
    return "Draft"
