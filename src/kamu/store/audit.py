"""Append-only audit log: SQLite with a hash chain.

Each event's hash covers the previous event's hash and the event's canonical
JSON, so any edit, deletion or reordering breaks the chain. Triggers refuse
UPDATE and DELETE. The gateway user owns the file, so this makes tampering
detectable, not impossible; the chain head is also written to the system log
(the journal) every ``anchor_every`` events and at shutdown.

No message or tool content is recorded unless full-content logging is on.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kamu.protocol.canonical import canonical_json

log = logging.getLogger("kamu.audit")

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_us INTEGER NOT NULL,
    event TEXT NOT NULL,
    data TEXT NOT NULL,
    prev TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts_us);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""

# Fields an event may carry. Anything else is dropped, so content can't slip in by accident.
FIELDS = frozenset(
    {
        "conversation_id",
        "message_id",
        "device_id",
        "socket",
        "peer_uid",
        "tool",
        "tier",
        "decision",
        "outcome",
        "duration_ms",
        "args_sha256",
        "args",
        "approval_id",
        "reason",
        "code",
        "count",
        "chars",
        "model_state",
        "tainted",
        "private",
        "host",
        "detail",
        "server",
        "content",
        "unit",
    }
)
CONTENT_FIELDS = frozenset({"content"})


def event_hash(prev: str, ts_us: int, event: str, data: dict[str, Any]) -> str:
    body = canonical_json({"prev": prev, "ts_us": ts_us, "event": event, "data": data})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass
class VerifyResult:
    ok: bool
    count: int
    head: str
    broken_at: int | None = None


class AuditLog:
    def __init__(self, path: Path, *, log_content: bool = False, anchor_every: int = 50) -> None:
        self.path = path
        self.log_content = log_content
        self.anchor_every = anchor_every
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        row = self.db.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        self.seq: int = int(row[0]) if row else 0
        self.head: str = str(row[1]) if row else GENESIS
        self._since_anchor = 0

    def record(self, event: str, **fields: Any) -> str:
        data = {k: v for k, v in fields.items() if k in FIELDS and v is not None}
        if not self.log_content:
            for k in CONTENT_FIELDS:
                data.pop(k, None)
        dropped = set(fields) - FIELDS
        if dropped:
            log.warning("audit event %s: dropped unknown fields %s", event, sorted(dropped))
        for k, v in list(data.items()):
            if isinstance(v, float):
                data[k] = round(v) if k.endswith("_ms") else f"{v:.3f}"
        ts_us = time.time_ns() // 1000
        h = event_hash(self.head, ts_us, event, data)
        self.db.execute(
            "INSERT INTO events(ts_us, event, data, prev, hash) VALUES (?, ?, ?, ?, ?)",
            (ts_us, event, canonical_json(data), self.head, h),
        )
        self.seq += 1
        self.head = h
        self._since_anchor += 1
        if self._since_anchor >= self.anchor_every:
            self.anchor()
        return h

    def anchor(self) -> None:
        """Write the chain head to the system log, which the gateway can't rewrite."""
        log.info("audit chain head seq=%d hash=%s", self.seq, self.head)
        self._since_anchor = 0

    def query(self, since: float | None = None, limit: int = 50) -> list[dict[str, Any]]:
        import json

        if since is not None:
            rows = self.db.execute(
                "SELECT seq, ts_us, event, data FROM events WHERE ts_us >= ? ORDER BY seq DESC LIMIT ?",
                (int(since * 1_000_000), limit),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT seq, ts_us, event, data FROM events ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{"seq": s, "ts": t / 1e6, "event": e, **json.loads(d)} for s, t, e, d in reversed(rows)]

    def verify(self) -> VerifyResult:
        import json

        prev = GENESIS
        n = 0
        for seq, ts_us, event, data, p, h in self.db.execute(
            "SELECT seq, ts_us, event, data, prev, hash FROM events ORDER BY seq"
        ):
            if p != prev or event_hash(prev, ts_us, event, json.loads(data)) != h:
                return VerifyResult(False, n, prev, broken_at=seq)
            prev = h
            n += 1
        return VerifyResult(True, n, prev)

    def close(self) -> None:
        if self._since_anchor:
            self.anchor()
        self.db.close()
