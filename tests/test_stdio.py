"""Integration check against two installed hub processes."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client
from fastmcp.client.transports.stdio import StdioTransport

HUB = Path(__file__).resolve().parents[2] / "shepard-mcp-hub/.venv/bin/shepard-mcp-hub"


async def check(root):
    def hub():
        env = {"MAILBOX_DIR": root, "MAILBOX_ALLOW": "A,B"}
        return Client(StdioTransport(str(HUB), [], env=env, keep_alive=False))

    async with hub() as a, hub() as b:
        a_token = (await a.call_tool("mailbox_register", {"name": "A"})).data["token"]
        b_token = (await b.call_tool("mailbox_register", {"name": "B"})).data["token"]
        assert len((await a.call_tool("mailbox_list", {})).data["agents"]) == 2
        pending = asyncio.create_task(b.call_tool("mailbox_wait", {"token": b_token, "timeout": 5}))
        await asyncio.sleep(0.2)
        sent = await a.call_tool("mailbox_send", {"token": a_token, "to": "B", "content": "hello"})
        message, = (await pending).data["messages"]
        assert message["id"] == sent.data["id"]
        print(message)
        await b.call_tool("mailbox_reply", {"token": b_token, "message_id": message["id"], "content": "ok"})
        reply, = (await a.call_tool("mailbox_read", {"token": a_token})).data["messages"]
        assert reply["content"] == "ok" and reply["thread_id"] == message["id"]


if __name__ == "__main__":
    with TemporaryDirectory(dir="/tmp") as root:
        asyncio.run(check(root))
    print("ok")
