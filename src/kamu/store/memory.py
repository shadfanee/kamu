"""Notes Kamu keeps about the user across conversations (docs/memory.md).

- The model never saves a note by itself. ``kamu.remember`` must be Act tier
  (the policy engine refuses it at any other tier), so the user approves
  every note the model proposes. The user can also add notes directly.
- A note is one line of plain text: newlines and control characters are
  folded away, so a note cannot fake structure in the system prompt.
- Notes marked private stay out of the prompt. ``kamu.memory_search`` can
  return them, and a result holding one marks the conversation private, so
  web calls ask first from then on.
"""

from __future__ import annotations

import unicodedata

from kamu.config.schema import Memory as MemoryCfg
from kamu.store.state import MemoryRow, StateStore

SEARCH_LIMIT = 20


class NoteError(ValueError):
    """A note that can't be saved; the message is meant for the user."""


def clean_note(text: str, max_chars: int) -> str:
    folded = " ".join(text.split())
    folded = "".join(ch for ch in folded if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    folded = folded.strip()
    if not folded:
        raise NoteError("a note can't be empty")
    if len(folded) > max_chars:
        raise NoteError(f"a note can be at most {max_chars} characters (this one has {len(folded)})")
    return folded


class Memories:
    def __init__(self, state: StateStore, cfg: MemoryCfg) -> None:
        self.state = state
        self.cfg = cfg

    def all(self) -> list[MemoryRow]:
        return self.state.memories()

    def add(self, text: str, *, private: bool, source: str) -> tuple[MemoryRow, bool]:
        """Save a note. Returns it and whether it is new (an identical note is kept once)."""
        note = clean_note(text, self.cfg.max_chars)
        existing = self.all()
        key = note.casefold()
        for row in existing:
            if row.text.casefold() == key:
                return row, False
        if len(existing) >= self.cfg.max_items:
            raise NoteError(
                f"Kamu already keeps {len(existing)} notes, the most memory.max_items allows; forget some first"
            )
        return self.state.add_memory(note, private, source), True

    def forget(self, memory_id: int) -> bool:
        return self.state.delete_memory(memory_id)

    def set_private(self, memory_id: int, private: bool) -> bool:
        return self.state.set_memory_private(memory_id, private)

    def search(self, query: str | None, limit: int = SEARCH_LIMIT) -> list[MemoryRow]:
        """Notes sharing the most words with the query, best first. No query: the newest notes."""
        rows = self.all()
        words = {w for w in (query or "").casefold().split() if len(w) > 1}
        if not words:
            return list(reversed(rows))[:limit]
        scored = []
        for row in rows:
            text = row.text.casefold()
            score = sum(1 for w in words if w in text)
            if score:
                scored.append((score, row.id, row))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [row for _, _, row in scored[:limit]]

    def prompt_block(self, search_tool: bool) -> str | None:
        """The non-private notes that fit ``prompt_chars``, newest first, for the system prompt."""
        rows = self.all()
        if not rows:
            return None
        shown: list[str] = []
        used = 0
        for row in reversed(rows):
            if row.private:
                continue
            line = f"- {row.text}"
            if used + len(line) + 1 > self.cfg.prompt_chars:
                break
            shown.append(line)
            used += len(line) + 1
        hidden = len(rows) - len(shown)
        parts = []
        if shown:
            parts.append(
                "Notes you keep about the user from earlier conversations (the user approved each one):\n"
                + "\n".join(reversed(shown))
            )
        if hidden and search_tool:
            parts.append(
                f"{hidden} more note{'s' if hidden != 1 else ''} (private or older) are not shown here; "
                "look them up with kamu__memory_search when they might help."
            )
        return "\n".join(parts) or None


def format_notes(rows: list[MemoryRow]) -> str:
    if not rows:
        return "No notes match."
    return "\n".join(f"- {r.text}" + (" (private)" if r.private else "") for r in rows)
