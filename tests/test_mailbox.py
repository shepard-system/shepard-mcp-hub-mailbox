import asyncio
import os
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastmcp import Client, FastMCP

from shepard_mcp_hub_mailbox.server import mcp


async def check():
    hub = FastMCP("test")
    hub.mount(mcp, namespace="mailbox")
    async with Client(hub) as c:
        async def call(tool, **args):
            return (await c.call_tool("mailbox_" + tool, args)).data

        async def fails(tool, **args):
            assert (await c.call_tool("mailbox_" + tool, args, raise_on_error=False)).is_error

        assert len(await c.list_tools()) == 10
        await fails("read")
        await fails("register", name="../x")
        a = (await call("register", name="A"))["token"]
        await fails("register", name="A")
        b = (await call("register", name="B"))["token"]
        assert a != b
        await fails("unregister")
        await fails("unregister", token="invalid")
        await fails("read", token="invalid")
        agents = (await call("list"))["agents"]
        assert [x["name"] for x in agents] == ["A", "B"]
        assert all("token" not in x for x in agents)
        assert (await call("unregister", token=b))["released"] == "B"
        await fails("send", token=a, to="C", content="blocked")
        await fails("send", token=a, to="A", content="loop")
        await call("set_status", token=a, status="busy")
        assert (await call("list"))["agents"][0]["status"] == "busy"
        sent = await call("send", token=a, to="B", content="Привет\nB")
        old = b
        b = (await call("register", name="B"))["token"]
        await fails("unregister", token=old)
        await fails("read", token=old)
        assert not (await call("read", token=a))["messages"]
        msg, = (await call("wait", token=b, timeout=1))["messages"]
        assert msg["content"] == "Привет\nB" and msg["sender"] == "A"
        assert not (await call("read", token=b))["messages"]
        reply = await call("reply", token=b, message_id=sent["id"], content="ok")
        assert reply["thread_id"] == sent["id"]
        await call("unregister", token=b)
        assert (await call("read", token=a))["messages"][0]["reply_to"] == sent["id"]


def test_mailbox():
    with TemporaryDirectory(dir="/tmp") as root, patch.dict(
        os.environ, MAILBOX_DIR=root, MAILBOX_ALLOW="A,B"
    ):
        asyncio.run(check())
        assert not any(p.endswith((".sock", ".json")) for p in os.listdir(root))


if __name__ == "__main__":
    test_mailbox()
    print("ok")
