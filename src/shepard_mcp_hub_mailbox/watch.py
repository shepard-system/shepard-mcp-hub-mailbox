"""Per-session watcher, started by hook.py: long-polls the hub and wakes its own agent session.

Usage: python -m shepard_mcp_hub_mailbox.watch <provider> <session_id> <pid>, mailbox token on stdin.
It holds a flock on its pidfile while alive, exits when <pid> dies (0 = do not watch a pid) or on
SIGTERM, and unregisters on the way out."""

import asyncio
import fcntl
import json
import logging
import os
import signal
import socket
import sys
from contextlib import suppress
from logging.handlers import RotatingFileHandler

from fastmcp import Client
from fastmcp.exceptions import ToolError

from .hook import ROOT, pidfile

log = logging.getLogger("shepard.mailbox.watch")


def alive(pid):
    if not pid:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


NOTICE = ("Shepard mailbox: new mail from {sender}, id {id}. "
          "Call mailbox_read with this message_id, then mailbox_reply if it needs an answer.")


def wake_claude(notice):
    """Post to our own Claude session's socket: Claude documents this for scripts its hooks start."""
    frames = [{"type": "auth", "token": os.environ["CLAUDE_CODE_MESSAGING_TOKEN"]},
              {"type": "user", "message": {"role": "user", "content": notice}}]
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(os.environ["CLAUDE_CODE_MESSAGING_SOCKET"])
        sock.sendall("".join(json.dumps(f) + "\n" for f in frames).encode())


def wake(provider, message):
    """Tell the agent it has mail. Only the header goes in: the text stays behind mailbox_read."""
    log.info("mail %s from %s", message["id"], message["sender"])
    try:
        if provider == "claude":
            wake_claude(NOTICE.format(**message))
    except (OSError, KeyError) as e:
        log.warning("wake failed: %r", e)


async def watch(hub, token, provider, pid):
    while alive(pid):
        try:
            async with hub:
                while alive(pid):
                    result = await hub.call_tool("mailbox_wait", {"token": token, "timeout": 30})
                    for message in result.data["messages"]:
                        wake(provider, message)
        except ToolError:
            raise  # token rotated or expired: a newer watcher or nobody owns this session now
        except Exception as e:
            log.warning("hub unreachable, retry in 5 s: %s", e)
            await asyncio.sleep(5)


async def run(provider, session_id, pid, token):
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    hub = Client(os.environ["SHEPARD_HUB_URL"], auth=os.environ["SHEPARD_HUB_TOKEN"])
    try:
        await watch(hub, token, provider, pid)
    finally:
        with suppress(Exception):
            async with hub:
                await hub.call_tool("mailbox_unregister", {"token": token})
        log.info("stopped %s", session_id)


def main():
    provider, session_id, pid = sys.argv[1], sys.argv[2], int(sys.argv[3])
    token = sys.stdin.read().strip()
    handler = RotatingFileHandler(ROOT / "watch.log", maxBytes=1_000_000, backupCount=1)
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format=f"%(asctime)s {os.getpid()} %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per request otherwise
    with open(pidfile(session_id), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.write(str(os.getpid()))
        lock.flush()
        log.info("watching %s session %s, pid %s", provider, session_id, pid)
        try:
            asyncio.run(run(provider, session_id, pid, token))
        except asyncio.CancelledError:
            pass  # SIGTERM from hook.stop
        except ToolError as e:
            log.info("token no longer valid: %s", e)
        finally:
            # Only our own file: hook.stop may already have replaced it for a newer watcher.
            with suppress(FileNotFoundError):
                if os.stat(lock.name).st_ino == os.fstat(lock.fileno()).st_ino:
                    os.unlink(lock.name)


if __name__ == "__main__":
    main()
