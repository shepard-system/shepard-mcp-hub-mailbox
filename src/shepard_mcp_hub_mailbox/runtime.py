import asyncio
from secrets import token_urlsafe
from threading import RLock
from time import monotonic

from fastmcp.exceptions import ToolError
from fastmcp.server.lifespan import lifespan

from .lib.client import Client
from .lib.config import Config
from .lifecycle import Lease, writer_active
from .wake import notify

_lock = RLock()
_clients: dict[str, tuple[Client, Lease]] = {}


def _release(token):
    current, lease = _clients.pop(token)
    lease.close()
    current.close()


def _expire(now):
    for token, (_, lease) in list(_clients.items()):
        if lease.expired(now):
            _release(token)


def sweep():
    with _lock:
        _expire(monotonic())


def register(name: str, thread_id=None) -> dict:
    with _lock:
        now = monotonic()
        _expire(now)
        current = Client(Config.from_env())
        token = token_urlsafe(32)
        lease = Lease.start(current.root, thread_id, now)
        try:
            info = current.register(name)
        except Exception:
            lease.close()
            raise
        _clients[token] = current, lease
        return {**info, "token": token, "ttl_seconds": lease.ttl,
                "thread_bound": bool(lease.thread), "writer_detected": lease.last_writer is not None}


def client(token: str) -> Client:
    with _lock:
        now = monotonic()
        if token in _clients:
            current, lease = _clients[token]
            if not lease.expired(now):
                lease.deadline = now + lease.ttl
                return current
            _release(token)
        raise ToolError("Invalid or expired mailbox token")


def unregister(token: str) -> dict:
    with _lock:
        if token not in _clients:
            raise ToolError("Invalid or expired mailbox token")
        name = _clients[token][0].identity()
        _release(token)
        return {"released": name}


def heartbeat(token):
    with _lock:
        name = client(token).identity()
        lease = _clients[token][1]
        return {"name": name, "wake_from": lease.wake_from, "wake_status": lease.wake_status}


def auto_wake(token, sender, caller):
    with _lock:
        name = client(token).identity()
        lease = _clients[token][1]
        if sender is not None:
            if _clients[token][0].config.check(sender) == name:
                raise ToolError("Expected another mailbox")
            if not lease.thread or (caller and str(caller) != lease.thread):
                raise ToolError("Register with the current Codex thread ID first")
            if not writer_active(lease.thread):
                raise ToolError("No active Codex writer for this thread")
        lease.wake_from = sender
        lease.wake_status = "waiting" if sender else "disabled"
        return {"name": name, "wake_from": sender, "wake_status": lease.wake_status}


async def _deliver():
    while True:
        await asyncio.sleep(2)
        with _lock:
            enabled = [(c, lease, lease.wake_from) for c, lease in _clients.values()
                       if lease.wake_from]
        await asyncio.gather(*(notify(*args) for args in enabled))


async def _watch():
    while True:
        await asyncio.sleep(5)
        await asyncio.to_thread(sweep)


@lifespan
async def runtime(server):
    tasks = [asyncio.create_task(_watch()), asyncio.create_task(_deliver())]
    try:
        yield {}
    finally:
        for task in tasks:
            task.cancel()
        with _lock:
            for token in list(_clients):
                _release(token)
        await asyncio.gather(*tasks, return_exceptions=True)
