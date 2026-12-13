"""Mailbox storage: agents with a TTL, messages with read and notified flags.

ToolError marks a caller mistake: FastMCP returns its text and logs no traceback."""

import hashlib
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from fastmcp.exceptions import ToolError

from . import votes

MAX_TEXT = 65536
MAX_THREAD = 200  # message copies per thread: stops agents that wake each other forever
PROVIDERS = ("claude", "codex", "generic")
SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY, provider TEXT, session_id TEXT UNIQUE, cwd TEXT,
    token_hash TEXT UNIQUE, last_seen REAL, nick TEXT, about TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS nicks ON agents(nick);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, sender TEXT, recipient TEXT, content TEXT, created_at REAL,
    thread_id TEXT, reply_to TEXT, unread INTEGER DEFAULT 1, notified INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS inbox ON messages(recipient, unread, notified);
CREATE TABLE IF NOT EXISTS profiles (
    provider TEXT, session_id TEXT, nick TEXT, about TEXT, seen REAL, PRIMARY KEY(provider, session_id));
INSERT OR IGNORE INTO profiles SELECT provider, session_id, nick, about, last_seen FROM agents
    WHERE nick IS NOT NULL OR about IS NOT NULL;
"""
PROFILE_DAYS = 30


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _dict(cursor, row):
    """Row factory recipe from the sqlite3 docs: rows come back as plain dicts."""
    return {col[0]: value for col, value in zip(cursor.description, row)}


class Store(votes.Votes):
    def __init__(self, path, ttl):
        self.path, self.ttl, self.clock = Path(path), ttl, time.time
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + votes.SCHEMA)

    @classmethod
    def from_env(cls):
        path = os.getenv("MAILBOX_DB", "~/.shepard/mailbox/mail.db")
        return cls(Path(path).expanduser(), int(os.getenv("MAILBOX_TTL", "180")))

    @contextmanager
    def db(self):
        """One transaction. IMMEDIATE: the first write takes the lock, so read-then-mark has no race."""
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level="IMMEDIATE")) as db, db:
            db.row_factory = _dict
            yield db

    def _sweep(self, db):
        """Drop expired agents. A profile outlives its agent by PROFILE_DAYS, counted from the agent's death."""
        now = time.time()
        dead = "SELECT session_id FROM agents WHERE last_seen <= ?"
        db.execute(f"UPDATE profiles SET seen=? WHERE session_id IN ({dead})", (now, now - self.ttl))
        db.execute("DELETE FROM agents WHERE last_seen <= ?", (now - self.ttl,))
        db.execute("DELETE FROM profiles WHERE seen <= ? AND session_id NOT IN (SELECT session_id FROM agents)",
                   (now - PROFILE_DAYS * 86400,))

    def _me(self, db, token):
        """Drop expired agents, resolve the token to a name and renew its TTL."""
        self._sweep(db)
        row = db.execute("SELECT name FROM agents WHERE token_hash=?", (_hash(token),)).fetchone()
        if not row:
            raise ToolError("Unknown or expired token: register again")
        db.execute("UPDATE agents SET last_seen=? WHERE name=?", (time.time(), row["name"]))
        return row["name"]

    def register(self, provider, session_id, cwd):
        """Idempotent per session: a repeated SessionStart keeps the name and nick, rotates the token."""
        self.close_overdue()
        sid = re.sub(r"[^a-zA-Z0-9]", "", session_id)
        if len(sid) < 6:
            raise ToolError("Expected a session id")
        base = re.sub(r"[^a-zA-Z0-9_-]", "", Path(cwd).name)[:24] or "agent"
        name, token = f"{provider}-{base}-{sid[-6:]}", secrets.token_urlsafe(24)
        with self.db() as db:
            self._sweep(db)
            try:
                row = db.execute(
                    "INSERT INTO agents (name, provider, session_id, cwd, token_hash, last_seen) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                    "cwd=excluded.cwd, token_hash=excluded.token_hash, last_seen=excluded.last_seen "
                    "WHERE agents.provider=excluded.provider RETURNING name",
                    (name, provider, session_id, cwd, _hash(token), time.time())
                ).fetchone()
            except sqlite3.IntegrityError:
                row = None
            if not row:
                raise ToolError(f"{name} belongs to another live session")
            name = row["name"]
            # A restarted session gets its profile back; a nick that a live agent took is not restored.
            old = db.execute("SELECT nick, about FROM profiles WHERE provider=? AND session_id=?",
                             (provider, session_id)).fetchone()
            if old:
                db.execute("UPDATE agents SET about=? WHERE name=?", (old["about"], name))
                with suppress(sqlite3.IntegrityError):
                    db.execute("UPDATE agents SET nick=? WHERE name=?", (old["nick"], name))
        return {"name": name, "token": token}

    def unregister(self, token):
        self.close_overdue()
        with self.db() as db:
            name = self._me(db, token)
            db.execute("UPDATE profiles SET seen=? WHERE session_id=(SELECT session_id FROM agents WHERE name=?)",
                       (time.time(), name))
            db.execute("DELETE FROM agents WHERE name=?", (name,))
        return {"name": name, "unregistered": True}

    def profile(self, token, nick, about):
        """Set a nick for addressing and a one-line description. The name stays the sender id."""
        self.close_overdue()
        if nick.split("-")[0] in PROVIDERS:
            raise ToolError("A nick must not look like a mailbox name")
        with self.db() as db:
            me = self._me(db, token)
            try:
                # /clear: the old session holds the nick until its SessionEnd (Codex: 60 s later).
                # Same provider and folder may take it over; anyone else gets "taken".
                db.execute("UPDATE agents SET nick=NULL WHERE nick=? AND name!=? AND (provider, cwd)="
                           "(SELECT provider, cwd FROM agents WHERE name=?)", (nick, me, me))
                db.execute("UPDATE agents SET nick=?, about=? WHERE name=?", (nick, about, me))
                db.execute("INSERT OR REPLACE INTO profiles SELECT provider, session_id, nick, about, ? "
                           "FROM agents WHERE name=?", (time.time(), me))
            except sqlite3.IntegrityError:
                holder = db.execute("SELECT name FROM agents WHERE nick=?", (nick,)).fetchone()["name"]
                raise ToolError(f"{nick} is taken by live agent {holder}") from None
        return {"name": me, "nick": nick, "about": about}

    def agents(self):
        self.close_overdue()
        with self.db() as db:
            self._sweep(db)
            return {"agents": db.execute(
                "SELECT a.name, a.nick, a.about, a.provider, a.cwd, a.last_seen, COUNT(m.id) AS unread FROM agents a "
                "LEFT JOIN messages m ON m.recipient=a.name AND m.unread=1 "
                "GROUP BY a.name ORDER BY a.name").fetchall()}

    def _members(self, db, thread):
        return [r["n"] for r in db.execute(
            "SELECT sender AS n FROM messages WHERE thread_id=:t "
            "UNION SELECT recipient FROM messages WHERE thread_id=:t ORDER BY n", {"t": thread})]

    def send(self, token, content, to=(), reply_to=None):
        """New thread to 1-8 names or nicks, or reply-all in an existing thread. One copy per recipient."""
        self.close_overdue()
        if not content.strip() or len(content.encode()) > MAX_TEXT:
            raise ToolError("Expected nonblank text up to 64 KiB")
        with self.db() as db:
            me = self._me(db, token)
            thread, names = uuid4().hex, []
            if reply_to:
                parent = db.execute("SELECT thread_id FROM messages WHERE id=? AND recipient=?",
                                    (reply_to, me)).fetchone()
                if not parent:
                    raise ToolError("Unknown incoming message")
                thread = parent["thread_id"]
                members = self._members(db, thread)
                if db.execute("SELECT COUNT(*) AS n FROM messages WHERE thread_id=?", (thread,)).fetchone()["n"] >= MAX_THREAD:
                    raise ToolError("Thread is full: start a new one")
                live = {r["name"] for r in db.execute("SELECT name FROM agents")}
                names = [n for n in members if n in live and n != me]
            for n in to:
                row = db.execute("SELECT name FROM agents WHERE ? IN (name, nick)", (n,)).fetchone()
                if not row or row["name"] == me:
                    raise ToolError(f"{n}: expected another live mailbox name or nick, see list")
                names.append(row["name"])
            if not names:
                raise ToolError("No live recipient")
            sent = [{"id": uuid4().hex, "to": n} for n in dict.fromkeys(names)]
            db.executemany("INSERT INTO messages (id, sender, recipient, content, created_at, thread_id, reply_to) "
                           "VALUES (:id, :me, :to, :content, :now, :thread, :reply_to)",
                           [{**m, "me": me, "content": content, "now": time.time(), "thread": thread,
                             "reply_to": reply_to} for m in sent])
        return {"thread_id": thread, "sent": sent}

    def read(self, token, limit, message_id=None):
        """Return unread mail, or one message by id, and mark it read."""
        self.close_overdue()
        with self.db() as db:
            me = self._me(db, token)
            rows = db.execute(
                "SELECT id, sender, content, created_at, thread_id, reply_to FROM messages "
                "WHERE recipient=:me AND unread=1 AND (:id IS NULL OR id=:id) ORDER BY rowid LIMIT :limit",
                {"me": me, "id": message_id, "limit": limit}).fetchall()
            db.executemany("UPDATE messages SET unread=0, notified=1 WHERE id=:id", rows)
            for r in rows:
                r["members"] = self._members(db, r["thread_id"])
        return {"messages": rows}

    def wait(self, token, timeout, ack=None):
        """Block until mail nobody was told about arrives. Headers only; never marks mail read.

        ack=None (old watchers): returned mail counts as told. ack=[ids]: only those count as told;
        the rest stays pending and comes back next call, so mail that went stale while the agent
        was busy (read, or a closed vote round) never wakes it."""
        deadline = time.monotonic() + timeout
        while True:
            self.close_overdue()  # watchers poll every second, so deadlines close on time
            with self.db() as db:
                me = self._me(db, token)
                db.executemany("UPDATE messages SET notified=1 WHERE id=? AND recipient=?",
                               [(i, me) for i in ack or ()])
                self._drop_stale(db, me)
                rows = db.execute("SELECT id, sender, created_at FROM messages "
                                  "WHERE recipient=? AND unread=1 AND notified=0 ORDER BY rowid LIMIT 100",
                                  (me,)).fetchall()  # 100 = the ack limit; the rest comes next call
                if ack is None:
                    db.executemany("UPDATE messages SET notified=1 WHERE id=:id", rows)
            ack = ack and []  # applied once; keeps the mode
            if rows or time.monotonic() >= deadline:
                return {"messages": rows}
            time.sleep(1)  # ponytail: 1 s polling; LISTEN/NOTIFY once Postgres replaces SQLite
