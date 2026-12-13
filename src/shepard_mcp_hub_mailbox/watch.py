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
from pathlib import Path

from fastmcp import Client
from fastmcp.exceptions import ToolError
from websockets.asyncio.client import unix_connect

from .hook import ROOT, pidfile
from .votes import SKILL_SENDERS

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
          "Call mailbox_read with this message_id, then mailbox_reply if it needs an answer. "
          "If it is already read, ignore this notice.")
# Vote mail: mailbox_reply cannot cast a ballot, so the skill says what to do.
VOTE_NOTICE = ("Shepard mailbox: vote mail from {sender}, id {id}. Call mailbox_read with this message_id. "
               "If it is already read, ignore this notice. Then use the {sender} skill.")


def wake_claude(notice):
    """Post to our own Claude session's socket: Claude documents this for scripts its hooks start."""
    frames = [{"type": "auth", "token": os.environ["CLAUDE_CODE_MESSAGING_TOKEN"]},
              {"type": "user", "message": {"role": "user", "content": notice}}]
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(os.environ["CLAUDE_CODE_MESSAGING_SOCKET"])
        sock.sendall("".join(json.dumps(f) + "\n" for f in frames).encode())


async def rpc(ws, request_id, method, params):
    """One JSON-RPC call to the Codex app-server; skips its notifications."""
    await ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
    while True:
        response = json.loads(await ws.recv())
        if response.get("id") == request_id and "method" not in response:
            if "error" in response:
                raise RuntimeError(f"{method} failed: {response['error'].get('message')}")
            return response["result"]


async def wake_codex(thread, notice):
    """Start a turn in our own Codex thread through the local app-server. False: thread busy, retry."""
    home = Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser()
    path = home / "app-server-control" / "app-server-control.sock"
    async with asyncio.timeout(12), unix_connect(path=str(path), uri="ws://localhost/rpc") as ws:
        await rpc(ws, 1, "initialize", {"clientInfo": {"name": "shepard_mailbox", "version": "0.1.0"},
                                        "capabilities": {}})
        await ws.send(json.dumps({"method": "initialized", "params": {}}))
        thread_info = await rpc(ws, 2, "thread/read", {"threadId": thread, "includeTurns": False})
        if thread_info["thread"]["status"]["type"] != "idle":
            return False
        # Never replayed: a lost reply may still have started a paid turn.
        await rpc(ws, 3, "turn/start", {"threadId": thread, "input": [{"type": "text", "text": notice}]})
        return True


async def wake(provider, session_id, message):
    """Tell the agent it has mail; only the header goes in. False: try again on the next loop."""
    log.info("mail %s from %s", message["id"], message["sender"])
    try:
        notice = (VOTE_NOTICE if message["sender"] in SKILL_SENDERS else NOTICE).format(**message)
        if provider == "claude":
            wake_claude(notice)
        elif provider == "codex":
            return await wake_codex(session_id, notice)
    except Exception as e:
        log.warning("wake failed, dropped: %r", e)
    return True


async def watch(hub, token, provider, session_id, pid):
    acked = []  # woken for these; the next wait marks them told, the rest stays pending on the server
    while alive(pid):
        try:
            async with hub:
                while alive(pid):
                    args = {"token": token, "timeout": 30, "ack": acked}
                    messages = (await hub.call_tool("mailbox_wait", args)).data["messages"]
                    acked = []
                    for message in messages:
                        if not await wake(provider, session_id, message):
                            break  # Fetch pending headers again to skip read or expired mail.
                        acked.append(message["id"])
                    if messages and not acked:
                        # Busy Codex thread: retry later. Ack first, without sleeping: a watcher
                        # restart before the ack wakes again (at-least-once; the notice says to
                        # ignore mail that is already read).
                        await asyncio.sleep(5)
        except ToolError:
            raise  # token rotated or expired: a newer watcher or nobody owns this session now
        except Exception as e:
            log.warning("hub unreachable, retry in 5 s: %s", e)
            await asyncio.sleep(5)


async def run(provider, session_id, pid, token):
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    hub = Client(os.environ["SHEPARD_HUB_URL"], auth=os.environ["SHEPARD_HUB_TOKEN"])
    try:
        await watch(hub, token, provider, session_id, pid)
    finally:
        with suppress(Exception):
            async with hub:
                await hub.call_tool("mailbox_unregister", {"token": token})
        log.info("stopped %s", session_id)


def main():
    provider, session_id, pid = sys.argv[1], sys.argv[2], int(sys.argv[3])
    token = sys.stdin.read().strip()
    handler = RotatingFileHandler(ROOT / "watch.log", maxBytes=1_000_000, backupCount=1)
    # Libraries log at WARNING (httpx would add a line per request); our own logger at INFO.
    logging.basicConfig(level=logging.WARNING, handlers=[handler],
                        format=f"%(asctime)s {os.getpid()} %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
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
