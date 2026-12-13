"""Mailbox storage: agents with a TTL, messages with read and notified flags.

ToolError marks a caller mistake: FastMCP returns its text and logs no traceback."""

import hashlib
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from fastmcp.exceptions import ToolError

MAX_TEXT = 65536
SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY, provider TEXT, session_id TEXT UNIQUE, cwd TEXT,
    token_hash TEXT UNIQUE, last_seen REAL);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, sender TEXT, recipient TEXT, content TEXT, created_at REAL,
    thread_id TEXT, reply_to TEXT, unread INTEGER DEFAULT 1, notified INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS inbox ON messages(recipient, unread, notified);
"""


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, path, ttl):
        self.path, self.ttl = Path(path), ttl
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @classmethod
    def from_env(cls):
        path = os.getenv("MAILBOX_DB", "~/.shepard/mailbox/mail.db")
        return cls(Path(path).expanduser(), int(os.getenv("MAILBOX_TTL", "180")))

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _sweep(self, db):
        db.execute("DELETE FROM agents WHERE last_seen <= ?", (time.time() - self.ttl,))

    def _me(self, db, token):
        """Resolve a token to a live name and renew its TTL."""
        row = db.execute("SELECT name FROM agents WHERE token_hash=? AND last_seen > ?",
                         (_hash(token), time.time() - self.ttl)).fetchone()
        if not row:
            raise ToolError("Unknown or expired token: register again")
        db.execute("UPDATE agents SET last_seen=? WHERE name=?", (time.time(), row["name"]))
        return row["name"]

    def register(self, provider, session_id, cwd):
        """Idempotent per session: a repeated SessionStart keeps the name and rotates the token."""
        sid = re.sub(r"[^a-zA-Z0-9]", "", session_id)
        if len(sid) < 6:
            raise ToolError("Expected a session id")
        base = re.sub(r"[^a-zA-Z0-9_-]", "", Path(cwd).name)[:24] or "agent"
        name, token = f"{provider}-{base}-{sid[-6:]}", secrets.token_urlsafe(24)
        with self.db() as db:
            self._sweep(db)
            db.execute("DELETE FROM agents WHERE session_id=?", (session_id,))
            try:
                db.execute("INSERT INTO agents VALUES (?,?,?,?,?,?)",
                           (name, provider, session_id, cwd, _hash(token), time.time()))
            except sqlite3.IntegrityError:
                raise ToolError(f"{name} belongs to another live session") from None
        return {"name": name, "token": token}

    def unregister(self, token):
        with self.db() as db:
            name = self._me(db, token)
            db.execute("DELETE FROM agents WHERE name=?", (name,))
        return {"name": name, "unregistered": True}

    def agents(self):
        with self.db() as db:
            self._sweep(db)
            rows = db.execute(
                "SELECT a.name, a.provider, a.cwd, a.last_seen, COUNT(m.id) AS unread FROM agents a "
                "LEFT JOIN messages m ON m.recipient=a.name AND m.unread=1 GROUP BY a.name ORDER BY a.name")
            return {"agents": [dict(r) for r in rows]}

    def send(self, token, content, to=None, reply_to=None):
        if not content.strip() or len(content.encode()) > MAX_TEXT:
            raise ToolError("Expected nonblank text up to 64 KiB")
        with self.db() as db:
            me = self._me(db, token)
            mid = thread = uuid4().hex
            if reply_to:
                parent = db.execute("SELECT sender, thread_id FROM messages WHERE id=? AND recipient=?",
                                    (reply_to, me)).fetchone()
                if not parent:
                    raise ToolError("Unknown incoming message")
                to, thread = parent
            live = db.execute("SELECT 1 FROM agents WHERE name=? AND last_seen > ?",
                              (to, time.time() - self.ttl)).fetchone()
            if to == me or not live:
                raise ToolError("Expected another live mailbox, see list")
            db.execute("INSERT INTO messages (id, sender, recipient, content, created_at, thread_id, reply_to) "
                       "VALUES (?,?,?,?,?,?,?)", (mid, me, to, content, time.time(), thread, reply_to))
        return {"id": mid, "thread_id": thread, "to": to}

    def read(self, token, limit, message_id=None):
        """Return unread mail and mark it read."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            me = self._me(db, token)
            sql, params = "WHERE recipient=? AND unread=1", [me]
            if message_id:
                sql, params = sql + " AND id=?", [*params, message_id]
            rows = [dict(r) for r in db.execute(
                "SELECT id, sender, content, created_at, thread_id, reply_to FROM messages "
                f"{sql} ORDER BY rowid LIMIT ?", (*params, limit))]
            db.executemany("UPDATE messages SET unread=0, notified=1 WHERE id=:id", rows)
        return {"messages": rows}

    def wait(self, token, timeout):
        """Block until mail nobody was told about arrives. Headers only; never marks mail read."""
        deadline = time.monotonic() + timeout
        while True:
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                me = self._me(db, token)
                rows = [dict(r) for r in db.execute(
                    "SELECT id, sender, created_at FROM messages "
                    "WHERE recipient=? AND unread=1 AND notified=0 ORDER BY rowid", (me,))]
                db.executemany("UPDATE messages SET notified=1 WHERE id=:id", rows)
            if rows or time.monotonic() >= deadline:
                return {"messages": rows}
            time.sleep(1)  # ponytail: 1 s polling; LISTEN/NOTIFY once Postgres replaces SQLite
