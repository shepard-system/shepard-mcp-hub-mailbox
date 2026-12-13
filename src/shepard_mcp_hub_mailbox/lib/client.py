import fcntl
import json
import os
import select
import socket
import sqlite3
import time
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from fastmcp.exceptions import ToolError

from .config import Config


class Client:
    """One local identity per registration. The private directory is the trust boundary."""

    def __init__(self, config: Config):
        self.config = config
        self.root = config.root
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if self.root.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ToolError("Mailbox directory must be private (0700) and owned by you")
        self.lock = RLock()
        self.session = None
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY, sender TEXT, recipient TEXT, content TEXT,
                created_at TEXT, thread_id TEXT, reply_to TEXT, unread INTEGER DEFAULT 1)""")
            db.execute("CREATE INDEX IF NOT EXISTS inbox ON messages(recipient, unread)")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.root / "mail.db")) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def identity(self):
        if not self.session:
            raise ToolError("Register first")
        return self.config.check(self.session["name"])

    def publish(self):
        path = self.root / (self.identity() + ".json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.session))
        tmp.replace(path)
        return self.session.copy()

    def register(self, name):
        with self.lock:
            self.config.check(name)
            if self.session:
                raise ToolError("Client already registered")
            guard = (self.root / (name + ".lock")).open("a")
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                guard.close()
                raise ToolError("Name already active") from None
            self.guard = guard
            self.path = self.root / f"{os.getpid()}-{uuid4().hex[:8]}.sock"
            try:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            except OSError:
                guard.close()
                raise
            self.session = dict(name=name, pid=os.getpid(), status="idle", socket=str(self.path))
            try:
                self.path.unlink(missing_ok=True)
                self.sock.bind(str(self.path))
                self.sock.setblocking(False)
                return self.publish()
            except Exception:
                self.close()
                raise

    def close(self):
        with self.lock:
            if self.session:
                self.sock.close()
                for path in (self.path, self.root / (self.session["name"] + ".json")):
                    with suppress(OSError):
                        path.unlink(missing_ok=True)
                self.session = None
                self.guard.close()

    def status(self, status):
        with self.lock:
            self.identity()
            self.session["status"] = status
            return self.publish()

    def agents(self, limit):
        result = []
        for path in sorted(self.root.glob("*.json")):
            try:
                self.config.check(path.stem)
                with path.with_suffix(".lock").open("a") as guard:
                    try:
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        result.append(json.loads(path.read_text()))
                    else:
                        path.unlink(missing_ok=True)
            except (ToolError, ValueError, OSError):
                continue
            if len(result) >= limit:
                break
        return {"agents": result}

    def send(self, content, to=None, reply_to=None, *, acknowledge=False):
        with self.lock, self.db() as db:
            sender = self.identity()
            if not content.strip() or len(content.encode()) > 65536:
                raise ToolError("Expected nonblank text up to 64 KiB")
            mid = uuid4().hex
            thread = mid
            if reply_to:
                parent = db.execute(
                    "SELECT sender, thread_id FROM messages WHERE id=? AND recipient=?",
                    (reply_to, sender),
                ).fetchone()
                if not parent:
                    raise ToolError("Unknown incoming message")
                to, thread = parent
            if not to or self.config.check(to) == sender:
                raise ToolError("Expected another mailbox")
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,1)",
                       (mid, sender, to, content, datetime.now(timezone.utc).isoformat(),
                        thread, reply_to))
            if acknowledge:
                self.acknowledge(db, reply_to)
            db.commit()
            # A datagram is only a wake-up hint. Never trust its contents.
            with suppress(OSError, ValueError, KeyError, TypeError):
                target = Path(json.loads((self.root / (to + ".json")).read_text())["socket"])
                if target.parent != self.root or target.suffix != ".sock":
                    raise ValueError
                self.sock.sendto(b'{"type":"mail"}\n', str(target))
            return {"id": mid, "thread_id": thread, "to": to, "queued": True}

    def acknowledge(self, db, message_id):
        updated = db.execute(
            "UPDATE messages SET unread=0 WHERE id=? AND recipient=? AND unread=1",
            (message_id, self.identity()),
        )
        if not updated.rowcount:
            raise ToolError("Message is no longer pending")

    def read(self, limit, timeout=0, *, pending_from=None, message_id=None):
        deadline = time.monotonic() + timeout
        with self.lock:
            name = self.identity()
            sock = self.sock
        while True:
            with self.lock, self.db() as db:
                if not self.session or self.sock is not sock:
                    raise ToolError("Session ended")
                db.execute("BEGIN IMMEDIATE")
                db.create_function("visible", 1, self.visible)
                # A listener owns its mailbox exclusively and acknowledges after processing.
                extra = ""
                params = [name]
                if pending_from is not None:
                    extra = " AND sender=? AND reply_to IS NULL"
                    params.append(self.config.check(pending_from))
                if message_id is not None:
                    extra += " AND id=?"
                    params.append(message_id)
                rows = db.execute(
                    "SELECT id, sender, recipient, content, created_at, thread_id, reply_to "
                    "FROM messages WHERE recipient=? AND unread=1 AND visible(sender)"
                    + extra + " ORDER BY rowid LIMIT ?",
                    (*params, limit),
                )
                messages = [dict(row) for row in rows]
                if messages:
                    if pending_from is None:
                        db.executemany("UPDATE messages SET unread=0 WHERE id=:id", messages)
                    return {"messages": messages}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"messages": []}
            try:
                if select.select([sock], [], [], min(1, remaining))[0]:
                    with suppress(BlockingIOError):
                        sock.recv(256)
            except (OSError, ValueError):
                with self.lock:
                    if not self.session or self.sock is not sock:
                        raise ToolError("Session ended") from None
                raise

    def visible(self, name):
        try:
            self.config.check(name)
            return True
        except ToolError:
            return False
