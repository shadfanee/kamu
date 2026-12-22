"""Notes Kamu keeps about the user across conversations (docs/memory.md).

Three kinds:

* ``general``: in every system prompt, newest first, up to ``prompt_chars``.
* ``specific``: kept out of the prompt. The gateway attaches the ones that
  match the user's own message (never tool output) to that message, and the
  model can search them. A full-text index (SQLite FTS5) ranks them.
* ``private``: encrypted at rest (kamu.store.sealed). The model sees only the
  label the user gave it. ``kamu.recall_private`` reveals one note for one
  reply, after the user approves; the gateway keeps it out of stored history,
  out of the audit log, and asks before any web call that contains it.

Rules for every kind: the model never saves a note by itself (``kamu.remember``
is Act tier, enforced by the policy engine); a note is one line of plain text
(newlines and control characters are folded away, so a note can't fake
structure in the prompt); the model can't edit or delete notes.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Literal

from kamu.config.schema import Memory as MemoryCfg
from kamu.store.sealed import NoteKey, SealError
from kamu.store.state import MemoryRow, StateStore

Kind = Literal["general", "specific", "private"]
KINDS: tuple[Kind, ...] = ("general", "specific", "private")
SEARCH_LIMIT = 20
NAME_CHARS = 60  # topics and labels
MAX_QUERY_WORDS = 32

# Common words that would make every note match. Kept short on purpose.
_STOPWORDS = frozenset(
    " ".join(
        (
            "a an and are as at be but by can do does for from had has have he her his how i if in into is it its",
            "me my no not of on or our she so than that the their them then there these they this to too us was",
            "we were what when where which who why will with would you your yours",
        )
    ).split()
)
_TAG = re.compile(r"<(\s*/?\s*kamu_notes)", re.IGNORECASE)
_DIGIT_RUN = re.compile(r"\d[\d\s./-]{3,}\d")


class NoteError(ValueError):
    """A note that can't be saved or shown; the message is meant for the user."""


def clean_note(text: str, max_chars: int, what: str = "a note") -> str:
    folded = " ".join(text.split())
    folded = "".join(ch for ch in folded if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    folded = folded.strip()
    if not folded:
        raise NoteError(f"{what} can't be empty")
    if len(folded) > max_chars:
        raise NoteError(f"{what} can be at most {max_chars} characters (this one has {len(folded)})")
    return folded


def words(text: str | None) -> list[str]:
    """Search words: lowercase letters and digits, no common words, at most 32, in order."""
    seen: dict[str, None] = {}
    for w in re.findall(r"[^\W_]+", (text or "").casefold()):
        if len(w) > 1 and w not in _STOPWORDS:
            seen.setdefault(w, None)
    return list(seen)[:MAX_QUERY_WORDS]


def _escape(text: str) -> str:
    return _TAG.sub(r"&lt;\1", text)


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def needles(plain: str) -> tuple[list[str], list[str]]:
    """What counts as a private note showing up in text: the whole note, and
    numbers or codes in it (compared with spaces and punctuation removed)."""
    full = " ".join(plain.casefold().split())
    exact = [full] if len(full) >= 4 else []
    codes = {_compact(m) for m in _DIGIT_RUN.findall(full)}
    for tok in re.findall(r"[\w-]+", full):
        c = _compact(tok)
        if any(ch.isdigit() for ch in c):
            codes.add(c)
    return exact, sorted(c for c in codes if len(c) >= 5)


class Memories:
    def __init__(self, state: StateStore, cfg: MemoryCfg, key: NoteKey | None = None) -> None:
        self.state = state
        self.cfg = cfg
        self.key = key
        self.fts = self._init_fts()
        self._seal_plaintext()
        self._reindex()

    # ---- storage ------------------------------------------------------------------

    @property
    def db(self) -> sqlite3.Connection:
        return self.state.db

    def _init_fts(self) -> bool:
        try:
            self.db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(topic, text, tokenize='porter unicode61')"
            )
        except sqlite3.OperationalError:
            return False  # SQLite without FTS5: plain word matching instead
        return True

    def _reindex(self) -> None:
        if not self.fts:
            return
        self.db.execute("DELETE FROM memories_fts")
        self.db.executemany(
            "INSERT INTO memories_fts(rowid, topic, text) VALUES (?, ?, ?)",
            [(r.id, r.topic or "", r.text) for r in self.all() if not r.private],
        )

    def _index(self, row: MemoryRow) -> None:
        if not self.fts:
            return
        self.db.execute("DELETE FROM memories_fts WHERE rowid = ?", (row.id,))
        if not row.private:
            self.db.execute(
                "INSERT INTO memories_fts(rowid, topic, text) VALUES (?, ?, ?)", (row.id, row.topic or "", row.text)
            )

    def _seal_plaintext(self) -> None:
        """Encrypt private notes that are still plaintext (from 0.4.0, or added before a key existed)."""
        if self.key is None:
            return
        for r in self.all():
            if r.private and not r.sealed:
                self.state.update_memory(r.id, r.kind, self.key.seal(r.text), True, None, r.label)

    def _store(self, kind: Kind, plain: str) -> tuple[str, bool]:
        if kind != "private":
            return plain, False
        if self.key is None:
            raise NoteError("private notes need an encryption key: set memory.key_credential (see docs/memory.md)")
        return self.key.seal(plain), True

    # ---- reading ------------------------------------------------------------------

    @property
    def private_available(self) -> bool:
        return self.key is not None

    def all(self) -> list[MemoryRow]:
        return self.state.memories()

    def get(self, memory_id: int) -> MemoryRow | None:
        return self.state.memory(memory_id)

    def reveal(self, memory_id: int) -> str:
        """The text of a private note. Callers decide who may see it."""
        row = self.get(memory_id)
        if row is None or not row.private:
            raise NoteError(f"there is no private note {memory_id}")
        if not row.sealed:
            return row.text
        if self.key is None:
            raise NoteError("private notes are locked: memory.key_credential is not set")
        try:
            return self.key.open(row.text)
        except SealError:
            raise NoteError(f"private note {memory_id} can't be decrypted with the current key") from None

    def private_texts(self) -> list[tuple[MemoryRow, str]]:
        out = []
        for r in self.all():
            if r.private:
                try:
                    out.append((r, self.reveal(r.id)))
                except NoteError:
                    continue
        return out

    def _same(self, plain: str) -> MemoryRow | None:
        key = plain.casefold()
        for r in self.all():
            if r.private:
                try:
                    text = self.reveal(r.id)
                except NoteError:
                    continue
            else:
                text = r.text
            if text.casefold() == key:
                return r
        return None

    # ---- writing ------------------------------------------------------------------

    def _name(self, value: str | None, what: str) -> str | None:
        return clean_note(value, NAME_CHARS, what) if value and value.strip() else None

    def add(
        self,
        text: str,
        *,
        kind: str = "general",
        topic: str | None = None,
        label: str | None = None,
        source: str,
    ) -> tuple[MemoryRow, bool]:
        """Save a note. Returns it and whether it is new (an identical note is kept once)."""
        k = self._kind(kind)
        plain = clean_note(text, self.cfg.max_chars)
        topic = self._name(topic, "a topic") if k == "specific" else None
        label = self._name(label, "a label") if k == "private" else None
        if k == "private" and label is None:
            raise NoteError("a private note needs a label, which the model sees instead of the note")
        same = self._same(plain)
        if same is not None:
            return same, False
        if len(self.all()) >= self.cfg.max_items:
            raise NoteError(f"Kamu already keeps {self.cfg.max_items} notes (memory.max_items); forget some first")
        stored, sealed = self._store(k, plain)
        row = self.state.add_memory(k, stored, sealed, topic, label, source)
        self._index(row)
        return row, True

    def edit(self, memory_id: int, text: str) -> MemoryRow:
        row = self._existing(memory_id)
        plain = clean_note(text, self.cfg.max_chars)
        stored, sealed = self._store(self._kind(row.kind), plain)
        self.state.update_memory(row.id, row.kind, stored, sealed, row.topic, row.label)
        return self._reload(row.id)

    def move(self, memory_id: int, kind: str, *, topic: str | None = None, label: str | None = None) -> MemoryRow:
        """Change a note's kind (and its topic or label)."""
        row = self._existing(memory_id)
        k = self._kind(kind)
        plain = self.reveal(row.id) if row.private else row.text
        new_topic = (
            (self._name(topic, "a topic") or (row.topic if row.kind == "specific" else None))
            if k == "specific"
            else None
        )
        new_label = (self._name(label, "a label") or row.label) if k == "private" else None
        if k == "private" and new_label is None:
            raise NoteError("a private note needs a label, which the model sees instead of the note")
        stored, sealed = self._store(k, plain)
        self.state.update_memory(row.id, k, stored, sealed, new_topic, new_label)
        return self._reload(row.id)

    def forget(self, memory_id: int) -> bool:
        ok = self.state.delete_memory(memory_id)
        if ok and self.fts:
            self.db.execute("DELETE FROM memories_fts WHERE rowid = ?", (memory_id,))
        return ok

    def _existing(self, memory_id: int) -> MemoryRow:
        row = self.get(memory_id)
        if row is None:
            raise NoteError(f"there is no note {memory_id}")
        return row

    def _reload(self, memory_id: int) -> MemoryRow:
        row = self._existing(memory_id)
        self._index(row)
        return row

    @staticmethod
    def _kind(kind: str) -> Kind:
        for k in KINDS:
            if kind == k:
                return k
        raise NoteError(f"a note is general, specific or private (not {kind!r})")

    # ---- finding notes ---------------------------------------------------------------

    def _ranked(self, query_words: list[str], rows: list[MemoryRow], limit: int) -> list[MemoryRow]:
        """``rows`` (never private) ranked by relevance to the words, best first."""
        if not query_words or not rows:
            return []
        by_id = {r.id: r for r in rows}
        if self.fts:
            q = " OR ".join(f'"{w}"' for w in query_words)
            hits = self.db.execute(
                "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ? ORDER BY bm25(memories_fts, 2.0, 1.0)",
                (q,),
            ).fetchall()
            return [by_id[h[0]] for h in hits if h[0] in by_id][:limit]
        scored = []
        for r in rows:
            hay = f"{r.topic or ''} {r.text}".casefold()
            score = sum(1 for w in query_words if w in hay)
            if score:
                scored.append((score, r.id, r))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [r for _, _, r in scored[:limit]]

    def search(self, query: str | None, limit: int = SEARCH_LIMIT) -> list[MemoryRow]:
        """General and specific notes for the model's search, best first. Never private ones.
        No query: the newest notes."""
        rows = [r for r in self.all() if not r.private]
        query_words = words(query)
        if not query_words:
            return list(reversed(rows))[:limit]
        return self._ranked(query_words, rows, limit)

    def match(self, message: str) -> list[MemoryRow]:
        """Specific notes that match the user's own message, within the match budget."""
        if self.cfg.match_notes == 0 or self.cfg.match_chars == 0:
            return []
        rows = [r for r in self.all() if r.kind == "specific"]
        picked: list[MemoryRow] = []
        used = 0
        for r in self._ranked(words(message), rows, self.cfg.match_notes):
            cost = len(r.text) + len(r.topic or "") + 6
            if used + cost > self.cfg.match_chars:
                break
            picked.append(r)
            used += cost
        return picked

    # ---- what the model sees -------------------------------------------------------

    def prompt_block(self, *, search_tool: bool, recall_tool: bool) -> str | None:
        """Notes for the system prompt: general notes, and what else exists."""
        rows = self.all()
        general = [r for r in rows if r.kind == "general"]
        shown: list[str] = []
        used = 0
        for r in reversed(general):
            line = f"- {r.text}"
            if used + len(line) + 1 > self.cfg.prompt_chars:
                break
            shown.append(line)
            used += len(line) + 1
        parts = []
        if shown:
            parts.append(
                "Notes you keep about the user from earlier conversations (the user approved each one):\n"
                + "\n".join(reversed(shown))
            )
        hidden = len(general) - len(shown)
        if hidden and search_tool:
            parts.append(
                f"{hidden} older note{'s are' if hidden != 1 else ' is'} not shown; look them up with kamu__memory_search."
            )
        specific = sum(1 for r in rows if r.kind == "specific")
        if specific:
            how = "; look them up with kamu__memory_search" if search_tool else ""
            parts.append(
                f"You also keep {specific} note{'s' if specific != 1 else ''} on specific topics. Matching ones are "
                f"attached to the user's message in <kamu_notes> tags{how}."
            )
        private = [r for r in rows if r.private]
        if private and recall_tool and self.private_available:
            labels = "; ".join(f"[{r.id}] {r.label}" for r in private)
            parts.append(
                "The user's private notes (you see only their labels). Read one with kamu__recall_private only "
                f"when this conversation needs it; the user approves each time: {labels}."
            )
        return "\n".join(parts) or None

    @staticmethod
    def match_block(rows: list[MemoryRow]) -> str | None:
        if not rows:
            return None
        lines = [f"- ({_escape(r.topic)}) {_escape(r.text)}" if r.topic else f"- {_escape(r.text)}" for r in rows]
        return (
            "<kamu_notes>\nNotes about the user that may help with this message (the user approved each one):\n"
            + "\n".join(lines)
            + "\n</kamu_notes>"
        )

    def leaks(self, text: str) -> list[str]:
        """Labels of private notes whose text, or a number or code in it, appears in ``text``."""
        hay = " ".join(text.casefold().split())
        compact = _compact(text)
        found = []
        for row, plain in self.private_texts():
            exact, codes = needles(plain)
            if any(n in hay for n in exact) or any(c in compact for c in codes):
                found.append(row.label or f"private note {row.id}")
        return found


def format_notes(rows: list[MemoryRow]) -> str:
    if not rows:
        return "No notes match."
    return "\n".join(f"- ({r.topic}) {r.text}" if r.topic else f"- {r.text}" for r in rows)
