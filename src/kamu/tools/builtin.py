"""Built-in tools (server name "kamu"). They never reach outside the gateway."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from kamu.config.schema import Locale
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

CURRENT_TIME = ToolSpec(
    server="kamu",
    name="current_time",
    description=(
        "The current date and time where the user is (or in another time zone). "
        "Use it for anything that depends on today's date or the time of day."
    ),
    parameters={
        "type": "object",
        "properties": {
            "timezone": {
                "type": "string",
                "maxLength": 64,
                "description": "Optional IANA time zone, e.g. 'Asia/Tokyo'. Default: the user's.",
            },
        },
        "additionalProperties": False,
    },
    untrusted=False,
    kind="builtin",
)

LOCATION = ToolSpec(
    server="kamu",
    name="location",
    description=(
        "The user's approximate location (a city or region, set by the user), and their time zone. "
        "Use it for local questions such as weather, opening hours or 'near me'."
    ),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
    untrusted=False,
    kind="builtin",
)

BUILTINS: dict[str, ToolSpec] = {s.name: s for s in (DRAFT_REPLY, CURRENT_TIME, LOCATION)}
BUILTIN_NAMES: frozenset[str] = frozenset(s.qualified for s in BUILTINS.values())


def user_tz(locale: Locale) -> tzinfo:
    if locale.timezone:
        return ZoneInfo(locale.timezone)
    local = datetime.now().astimezone().tzinfo
    return local or UTC


def tz_label(tz: tzinfo, now: datetime) -> str:
    key = getattr(tz, "key", None)
    return str(key) if key else (now.tzname() or "local time")


def _utc_offset(now: datetime) -> str:
    off = now.utcoffset()
    if off is None:
        return "UTC"
    minutes = int(off.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    h, m = divmod(abs(minutes), 60)
    return f"UTC{sign}{h:02d}:{m:02d}"


def describe_time(now: datetime, tz: tzinfo) -> str:
    return (
        f"{now.strftime('%A, %d %B %Y, %H:%M:%S')} {now.tzname() or ''}".rstrip()
        + f" ({tz_label(tz, now)}, {_utc_offset(now)}). ISO 8601: {now.isoformat(timespec='seconds')}"
    )


def today_note(locale: Locale, clock: Callable[[], float], time_tool: bool) -> str:
    """One line for the system prompt. Day precision keeps the prompt cache valid all day."""
    tz = user_tz(locale)
    now = datetime.fromtimestamp(clock(), tz)
    parts = [f"Today is {now.strftime('%A, %d %B %Y')} (time zone {tz_label(tz, now)})."]
    if locale.location:
        parts.append(f"The user is in {locale.location}.")
    if time_tool:
        parts.append("For the exact time, use kamu__current_time.")
    return " ".join(parts)


class BuiltinProvider:
    """Built-in tools. ``draft_reply`` only returns text; the gateway turns it into a card."""

    name = "kamu"
    untrusted = False

    def __init__(self, locale: Locale | None = None, clock: Callable[[], float] = time.time) -> None:
        self.locale = locale or Locale()
        self.clock = clock

    async def list_tools(self) -> list[ToolSpec]:
        return list(BUILTINS.values())

    async def call(self, tool: str, arguments: dict[str, Any], timeout: float) -> ToolResult:
        if tool == "draft_reply":
            return ToolResult(True, "The draft was shown to the user as a card. It has not been sent.")
        if tool == "current_time":
            return self._time(arguments.get("timezone"))
        if tool == "location":
            return self._location()
        return ToolResult(False, "unknown built-in tool", error_code="unknown_tool")

    def _time(self, zone: Any) -> ToolResult:
        if zone:
            try:
                tz: tzinfo = ZoneInfo(str(zone))
            except (ZoneInfoNotFoundError, ValueError):
                return ToolResult(False, f"unknown time zone {str(zone)[:64]!r}", error_code="tool_error")
        else:
            tz = user_tz(self.locale)
        now = datetime.fromtimestamp(self.clock(), tz)
        return ToolResult(True, describe_time(now, tz))

    def _location(self) -> ToolResult:
        tz = user_tz(self.locale)
        zone = tz_label(tz, datetime.fromtimestamp(self.clock(), tz))
        if not self.locale.location:
            return ToolResult(
                True,
                f"The user has not set a location. Their time zone is {zone}. "
                "Ask the user where they are if you need it.",
            )
        return ToolResult(True, f"{self.locale.location} (time zone {zone})")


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
