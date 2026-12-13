"""In-process FastMCP check. Run with uv run python tests/test_server.py."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client
from fastmcp.exceptions import ToolError


async def check(mcp):
    async def call(client, tool, **args):
        return (await client.call_tool(tool, args)).data

    async with Client(mcp) as author, Client(mcp) as voter:
        a = await call(author, "register", provider="codex", session_id="author", cwd="/work")
        b = await call(voter, "register", provider="claude", session_id="reviewer", cwd="/work")
        sent = await call(author, "send", token=a["token"], to=[b["name"]], content="hello")
        mid = sent["sent"][0]["id"]
        start = await call(author, "vote_start", token=a["token"], template="review",
                           voters=[b["name"]], options=["Keep the nick."])

        # Acknowledge only the first header. Both messages must still be unread.
        first, second = (await call(voter, "wait", token=b["token"], timeout=1, ack=[]))["messages"]
        assert first["id"] == mid and "content" not in first
        assert (await call(voter, "wait", token=b["token"], timeout=1, ack=[mid]))["messages"] == [second]
        message, = (await call(voter, "read", token=b["token"], message_id=mid))["messages"]
        assert message["sender"] == a["name"] and message["content"] == "hello"
        await call(voter, "reply", token=b["token"], message_id=mid, content="hi")
        reply, = (await call(author, "read", token=a["token"]))["messages"]
        assert reply["sender"] == b["name"] and reply["content"] == "hi"
        assert reply["reply_to"] == mid and reply["thread_id"] == sent["thread_id"]

        request, = (await call(voter, "read", token=b["token"]))["messages"]
        assert request["id"] == second["id"] and request["sender"] == "mailbox-review"
        ids = {"vote_id": start["vote_id"], "round_id": start["round_id"]}
        assert all(value in request["content"] for value in ids.values())
        assert "o1: Keep the nick." in request["content"]
        choice = {"choice": "yes", "reason": "The nick stays the same."}
        try:
            await call(voter, "vote", token=b["token"], **ids, ballot=[choice])
        except ToolError as error:
            assert "option" in str(error)
        else:
            raise AssertionError("Accepted a ballot without an option ID")

        vote = await call(voter, "vote", token=b["token"], **ids, ballot=[{"option": "o1", **choice}])
        assert vote["status"] == "passed"
        result, = (await call(author, "read", token=a["token"]))["messages"]
        assert result["sender"] == "mailbox-review" and result["thread_id"] == start["thread_id"]
        assert "PASSED" in result["content"] and start["vote_id"] in result["content"]
        status = await call(author, "vote_status", token=a["token"], vote_id=start["vote_id"])
        round_, = status["rounds"]
        assert status["final"] and round_["status"] == "passed"
        assert round_["options"][0]["reasons"] == [{"voter": b["name"], **choice}]


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        # server.py creates the store at import time.
        os.environ["MAILBOX_DB"] = str(Path(root) / "mail.db")
        from shepard_mcp_hub_mailbox.server import mcp

        asyncio.run(check(mcp))
    print("ok")
