"""Per-registration liveness for a shared hub and optional Codex SessionEnd hook."""
import fcntl
import json
import os
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from .lib.config import Config


def writer_active(thread: str) -> bool | None:
    """Return None if this Codex installation has no observable writer lock."""
    home = Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser()
    try:
        with (home / "thread-writer-locks" / f"{thread}.lock").open("rb") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    except OSError:
        return None


@dataclass
class Lease:
    deadline: float
    ttl: int
    thread: str | None = None
    marker: Path | None = None
    last_writer: float | None = None
    wake_from: str | None = None
    wake_status: str = "disabled"

    @classmethod
    def start(cls, root, thread_id, now):
        ttl = int(os.getenv("MAILBOX_TTL_SECONDS", "3600"))
        if ttl < 120:
            raise ValueError("MAILBOX_TTL_SECONDS must be at least 120")
        lease = cls(now + ttl, ttl)
        if thread_id:
            thread = str(UUID(thread_id))
            lease.thread = thread
            lease.marker = root / f"{thread}.{uuid4().hex}.lease"
            lease.marker.touch(mode=0o600, exist_ok=False)
            if writer_active(thread):
                lease.last_writer = now
        return lease

    def expired(self, now):
        if self.thread:
            try:
                self.marker.stat()
            except FileNotFoundError:
                return True
            except OSError:
                pass
            if writer_active(self.thread):
                self.last_writer = now
                self.deadline = now + self.ttl
            if self.last_writer is not None:
                return now - self.last_writer >= 30
        return now >= self.deadline

    def close(self):
        if self.marker:
            with suppress(OSError):
                self.marker.unlink()


def session_end(event):
    if event.get("hook_event_name") != "SessionEnd":
        return
    try:
        thread = str(UUID(str(event.get("session_id"))))
    except ValueError:
        return
    root = Config.from_env().root
    for marker in root.glob(f"{thread}.*.lease"):
        marker.unlink(missing_ok=True)


if __name__ == "__main__":
    session_end(json.load(sys.stdin))
