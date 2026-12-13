"""Check watcher retries without a live hub or Codex session."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shepard_mcp_hub_mailbox import watch


async def check(extra):
    first, second = {"id": "first"}, {"id": "second"}
    # On the next wait the server omits any expired request after the busy message.
    batches = [[first, second, *extra], [second], []]
    hub = AsyncMock()
    hub.call_tool.side_effect = [SimpleNamespace(data={"messages": batch}) for batch in batches]
    wake = AsyncMock(side_effect=[True, False, True, True])
    with patch.object(watch, "alive", lambda pid: hub.call_tool.await_count < len(batches)), \
            patch.object(watch, "wake", wake):
        await watch.watch(hub, "token", "codex", "session", 0)

    assert [call.args[1]["ack"] for call in hub.call_tool.await_args_list] == [
        [], ["first"], ["second"]
    ]
    assert [call.args[2] for call in wake.await_args_list] == [first, second, second]


if __name__ == "__main__":
    asyncio.run(check([]))
    asyncio.run(check([{"id": "expired"}]))
    print("ok")
