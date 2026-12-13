import asyncio
import fcntl
import json
import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client, FastMCP
from websockets.asyncio.client import unix_connect
from websockets.frames import Frame, Opcode
from websockets.http11 import Request
from websockets.server import ServerProtocol

from shepard_mcp_hub_mailbox import runtime, wake
from shepard_mcp_hub_mailbox.server import mcp


async def serve(sock, requests, thread, status, disconnect):
    loop = asyncio.get_running_loop()
    protocol = ServerProtocol()
    with sock:
        while data := await loop.sock_recv(sock, 65536):
            protocol.receive_data(data)
            for event in protocol.events_received():
                if isinstance(event, Request):
                    protocol.send_response(protocol.accept(event))
                elif isinstance(event, Frame) and event.opcode == Opcode.TEXT:
                    request = json.loads(event.data)
                    requests.append(request)
                    if "id" not in request:
                        continue
                    if request["method"] == "turn/start" and disconnect:
                        return
                    result = {1: {}, 2: {"thread": {"id": thread, "status": {"type": status}}},
                              3: {"turn": {"id": "test-turn"}}}[request["id"]]
                    protocol.send_text(json.dumps({"id": request["id"], "result": result}).encode())
            for packet in protocol.data_to_send():
                if not packet:
                    return
                await loop.sock_sendall(sock, packet)


class WakeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory(dir="/tmp")))
        self.enterContext(patch.dict(os.environ, MAILBOX_DIR=str(root), CODEX_HOME=str(root),
                                     MAILBOX_ALLOW="A,B,C"))
        self.enterContext(patch.object(socket.socket, "bind", return_value=None))
        self.thread = str(uuid4())
        locks = root / "thread-writer-locks"
        locks.mkdir()
        guard = self.enterContext((locks / f"{self.thread}.lock").open("a"))
        fcntl.flock(guard, fcntl.LOCK_EX)
        hub = FastMCP("test")
        hub.mount(mcp, namespace="mailbox")
        self.c = await self.enterAsyncContext(Client(hub))
        self.a = (await self.call("register", name="A", codex_thread_id=self.thread))["token"]
        self.b = (await self.call("register", name="B"))["token"]
        self.requests = []
        self.status = "idle"
        self.disconnect = False
        self.servers = []
        self.enterContext(patch.object(wake, "unix_connect", self.connect))
        self.receiver, self.lease = runtime._clients[self.a]

    def connect(self, path, **kwargs):
        self.assertTrue(path.endswith("app-server-control.sock"))
        client, server = socket.socketpair()
        server.setblocking(False)
        self.servers.append(asyncio.create_task(serve(server, self.requests, self.thread,
                                                       self.status, self.disconnect)))
        return unix_connect(sock=client, **kwargs)

    async def call(self, tool, **args):
        return (await self.c.call_tool("mailbox_" + tool, args)).data

    async def dispatch(self):
        await wake.notify(self.receiver, self.lease, "B")
        await asyncio.gather(*self.servers)

    async def test_real_websocket(self):
        await self.call("auto_wake", token=self.a, sender="B")
        c = (await self.call("register", name="C"))["token"]
        await self.call("send", token=c, to="A", content="other")
        await self.dispatch()
        self.assertFalse(self.requests)
        sent = await self.call("send", token=self.b, to="A", content="hidden message text")
        self.status = "active"
        await self.dispatch()
        self.assertEqual(self.lease.wake_status, "waiting_for_idle")
        self.status = "idle"
        await self.dispatch()
        await self.dispatch()
        starts = [r["params"] for r in self.requests if r["method"] == "turn/start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["threadId"], self.thread)
        self.assertIn(sent["id"], starts[0]["input"][0]["text"])
        self.assertNotIn(self.a, str(self.requests))
        self.assertNotIn('hidden message text', str(self.requests))
        self.assertEqual((await self.call("heartbeat", token=self.a))["wake_status"], "started")
        read = await self.call("read", token=self.a, message_id=sent["id"])
        self.assertEqual(read["messages"][0]["sender"], "B")
        self.assertEqual((await self.call("read", token=self.a))["messages"][0]["sender"], "C")
        await self.call("reply", token=self.a, message_id=sent["id"], content="ok")
        self.assertIsNone(wake.pending(runtime.client(self.b), "A"))

    async def test_lifespan_delivery(self):
        await self.call("auto_wake", token=self.a, sender="B")
        await self.call("send", token=self.b, to="A", content="ping")
        async with asyncio.timeout(6):
            while self.lease.wake_status != "started":
                await asyncio.sleep(0.1)
        await asyncio.gather(*self.servers)
        self.assertEqual([r["method"] for r in self.requests],
                         ["initialize", "initialized", "thread/read", "turn/start"])

    async def test_disconnect(self):
        await self.call("auto_wake", token=self.a, sender="B")
        self.disconnect = True
        await self.call("send", token=self.b, to="A", content="hello")
        await self.dispatch()
        await self.dispatch()
        self.assertEqual(self.lease.wake_status, "uncertain")
        self.assertEqual(sum(r["method"] == "turn/start" for r in self.requests), 1)
        self.assertEqual(len((await self.call("read", token=self.a))["messages"]), 1)

    async def test_opt_in(self):
        for token in [self.b, self.a]:
            result = await self.c.call_tool("mailbox_auto_wake", {"token": token, "sender": "B"},
                                            meta={"threadId": str(uuid4())}, raise_on_error=False)
            self.assertTrue(result.is_error)
        await self.call("auto_wake", token=self.a, sender="B")
        await self.call("auto_wake", token=self.a)
        self.assertIsNone(self.lease.wake_from)


if __name__ == "__main__":
    unittest.main()
