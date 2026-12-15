"""SQLite inbox / outbox / key-value state.

Everything the runtime knows lives in one file, so a crash or restart loses
nothing: the poll cursor, the per-user context_token, unanswered messages and
unsent replies are all rows here, not variables in memory.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id          INTEGER PRIMARY KEY,
    msg_id      TEXT UNIQUE,          -- server message id; dedupes re-delivery
    user_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,        -- text / image / voice / file / video
    text        TEXT NOT NULL,
    raw         TEXT NOT NULL,        -- full JSON as received, for replay
    received_at REAL NOT NULL,
    handled_at  REAL                  -- NULL = the brain has not seen it yet
);
CREATE TABLE IF NOT EXISTS outbox (
    id            INTEGER PRIMARY KEY,
    user_id       TEXT NOT NULL,
    text          TEXT NOT NULL,
    source        TEXT NOT NULL,      -- 'reply' / 'proactive' / 'manual'
    created_at    REAL NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
                  -- pending / sent / rejected (ret=-2) / skipped_window /
                  -- skipped_cap / failed
    attempts      INTEGER NOT NULL DEFAULT 0,
    sent_at       REAL,
    server_msg_id TEXT,
    error         TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    id     INTEGER PRIMARY KEY,
    role   TEXT NOT NULL,             -- user / assistant
    text   TEXT NOT NULL,
    ts     REAL NOT NULL,
    source TEXT NOT NULL              -- 'live' / 'openclaw-import' / 'proactive'
);
CREATE TABLE IF NOT EXISTS memories (
    id      INTEGER PRIMARY KEY,
    text    TEXT NOT NULL,
    ts      REAL NOT NULL,
    source  TEXT NOT NULL,            -- 'tool' / 'nightly' / 'manual'
    retired REAL                      -- set when superseded or removed
);
CREATE TABLE IF NOT EXISTS reminders (
    id       INTEGER PRIMARY KEY,
    due_ts   REAL NOT NULL,
    note     TEXT NOT NULL,
    created  REAL NOT NULL,
    fired_at REAL,
    result   TEXT
);
"""

MIGRATIONS = [
    # outbox.not_before: lets the brain space out bubbles like a person typing
    ("outbox", "not_before", "ALTER TABLE outbox ADD COLUMN not_before REAL"),
    # outbox.media_path: an image to send instead of text
    ("outbox", "media_path", "ALTER TABLE outbox ADD COLUMN media_path TEXT"),
]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None)  # autocommit
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(ddl)

    # ── kv ────────────────────────────────────────────────────────────
    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def put(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    # ── inbox ─────────────────────────────────────────────────────────
    def add_inbound(self, msg_id: str, user_id: str, kind: str, text: str,
                    raw: dict, now: Optional[float] = None) -> bool:
        """Insert a received message. Returns False if it was a duplicate."""
        now = time.time() if now is None else now
        cur = self.db.execute(
            "INSERT OR IGNORE INTO inbox(msg_id,user_id,kind,text,raw,received_at) "
            "VALUES(?,?,?,?,?,?)",
            (msg_id, user_id, kind, text, json.dumps(raw, ensure_ascii=False), now),
        )
        if cur.rowcount == 0:
            return False
        # A user message reopens the 24h send window and resets the burst count.
        self.put(f"last_user_at:{user_id}", now)
        self.put(f"sent_since_user:{user_id}", 0)
        return True

    def unhandled(self) -> list:
        return self.db.execute(
            "SELECT * FROM inbox WHERE handled_at IS NULL ORDER BY id"
        ).fetchall()

    def mark_handled(self, ids: list, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self.db.executemany(
            "UPDATE inbox SET handled_at=? WHERE id=?", [(now, i) for i in ids]
        )

    # ── outbox ────────────────────────────────────────────────────────
    def enqueue(self, user_id: str, text: str, source: str,
                now: Optional[float] = None, not_before: Optional[float] = None,
                media_path: Optional[str] = None) -> int:
        now = time.time() if now is None else now
        cur = self.db.execute(
            "INSERT INTO outbox(user_id,text,source,created_at,not_before,media_path) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, text, source, now, not_before, media_path),
        )
        return cur.lastrowid

    def pending(self, now: Optional[float] = None) -> list:
        now = time.time() if now is None else now
        return self.db.execute(
            "SELECT * FROM outbox WHERE status='pending' "
            "AND (not_before IS NULL OR not_before <= ?) ORDER BY id", (now,)
        ).fetchall()

    # ── conversation turns (what the brain sees as history) ──────────
    def add_turn(self, role: str, text: str, source: str = "live",
                 ts: Optional[float] = None) -> int:
        ts = time.time() if ts is None else ts
        return self.db.execute(
            "INSERT INTO turns(role,text,ts,source) VALUES(?,?,?,?)", (role, text, ts, source)
        ).lastrowid

    def turns_since(self, first_id: int) -> list:
        return self.db.execute(
            "SELECT * FROM turns WHERE id >= ? ORDER BY id", (first_id,)
        ).fetchall()

    def finish(self, out_id: int, status: str, *, server_msg_id: Optional[str] = None,
               error: Optional[str] = None, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self.db.execute(
            "UPDATE outbox SET status=?, attempts=attempts+1, sent_at=?, "
            "server_msg_id=?, error=? WHERE id=?",
            (status, now if status == "sent" else None, server_msg_id, error, out_id),
        )

    def bump_attempt(self, out_id: int, error: str) -> int:
        self.db.execute(
            "UPDATE outbox SET attempts=attempts+1, error=? WHERE id=?", (error, out_id)
        )
        return self.db.execute(
            "SELECT attempts FROM outbox WHERE id=?", (out_id,)
        ).fetchone()["attempts"]

    # ── long-term memory + self-set reminders (written by tools) ─────
    def add_memory(self, text: str, source: str = "tool") -> int:
        return self.db.execute("INSERT INTO memories(text,ts,source) VALUES(?,?,?)",
                               (text, time.time(), source)).lastrowid

    def memories(self, limit: int = 200) -> list:
        return self.db.execute(
            "SELECT * FROM memories WHERE retired IS NULL ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()[::-1]

    def add_reminder(self, due_ts: float, note: str) -> int:
        return self.db.execute("INSERT INTO reminders(due_ts,note,created) VALUES(?,?,?)",
                               (due_ts, note, time.time())).lastrowid

    def due_reminders(self, now: Optional[float] = None) -> list:
        now = time.time() if now is None else now
        return self.db.execute(
            "SELECT * FROM reminders WHERE fired_at IS NULL AND due_ts <= ? ORDER BY due_ts",
            (now,)).fetchall()

    def fire_reminder(self, rid: int, result: str) -> None:
        self.db.execute("UPDATE reminders SET fired_at=?, result=? WHERE id=?",
                        (time.time(), result[:300], rid))

    def counts(self) -> dict:
        q = lambda sql: [tuple(r) for r in self.db.execute(sql).fetchall()]  # noqa: E731
        return {
            "inbox": q("SELECT handled_at IS NOT NULL, COUNT(*) FROM inbox GROUP BY 1"),
            "outbox": q("SELECT status, COUNT(*) FROM outbox GROUP BY 1"),
        }
