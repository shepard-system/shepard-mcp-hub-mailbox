import asyncio
import fcntl
import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client, FastMCP

from shepard_mcp_hub_mailbox import runtime
from shepard_mcp_hub_mailbox.lifecycle import session_end
from shepard_mcp_hub_mailbox.server import mcp


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="/tmp")))
        self.enterContext(patch.dict(os.environ, MAILBOX_DIR=str(self.root),
                                     CODEX_HOME=str(self.root), MAILBOX_ALLOW="A,B",
                                     MAILBOX_TTL_SECONDS="120"))
        self.enterContext(patch.object(socket.socket, "bind", return_value=None))
        self.clock = self.enterContext(patch.object(runtime, "monotonic", return_value=0))
        self.locks = self.root / "thread-writer-locks"
        self.locks.mkdir()
        hub = FastMCP("test")
        hub.mount(mcp, namespace="mailbox")
        self.c = await self.enterAsyncContext(Client(hub))

    def writer(self, thread):
        guard = self.enterContext((self.locks / f"{thread}.lock").open("a"))
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return guard

    async def register(self, name, thread=None):
        meta = {"threadId": thread} if thread else {}
        return (await self.c.call_tool("mailbox_register", {"name": name}, meta=meta)).data

    async def names(self):
        result = await self.c.call_tool("mailbox_list", {})
        return [agent["name"] for agent in result.data["agents"]]

    async def test_writer_and_grace(self):
        a, b = str(uuid4()), str(uuid4())
        self.writer(a)
        guard = self.writer(b)
        one = await self.register("A", a)
        two = await self.register("B", b)
        self.assertTrue(one["writer_detected"])
        self.clock.return_value = 7200
        self.assertEqual(await self.names(), ["A", "B"])
        guard.close()
        self.clock.return_value += 10
        self.assertEqual(await self.names(), ["A", "B"])
        self.clock.return_value += 21
        self.assertEqual(await self.names(), ["A"])
        self.assertFalse((self.root / "B.json").exists())
        self.assertNotEqual((await self.register("B"))["token"], two["token"])
        self.assertTrue((await self.c.call_tool("mailbox_heartbeat", {"token": two["token"]},
                                                raise_on_error=False)).is_error)

    async def test_hook_and_reuse(self):
        thread = str(uuid4())
        self.writer(thread)
        result = await self.c.call_tool("mailbox_register", {"name": "A", "codex_thread_id": thread})
        self.assertTrue(result.data["thread_bound"])
        await self.register("B", str(uuid4()))
        session_end({"hook_event_name": "Stop", "session_id": thread})
        session_end({"hook_event_name": "SessionEnd", "session_id": "*"})
        self.assertEqual(await self.names(), ["A", "B"])
        session_end({"hook_event_name": "SessionEnd", "session_id": thread})
        await self.register("A", thread)
        self.assertEqual(await self.names(), ["A", "B"])

    async def test_background_release(self):
        await self.register("A")
        self.clock.return_value = 121
        async with asyncio.timeout(8):
            while (self.root / "A.json").exists():
                await asyncio.sleep(0.1)
        self.assertFalse(runtime._clients)

    async def test_heartbeat_and_expiry(self):
        a = await self.register("A")
        await self.register("B")
        self.clock.return_value = 100
        await self.c.call_tool("mailbox_heartbeat", {"token": a["token"]})
        self.clock.return_value = 121
        self.assertEqual(await self.names(), ["A"])
        self.clock.return_value = 221
        self.assertEqual(await self.names(), [])


if __name__ == "__main__":
    unittest.main()
