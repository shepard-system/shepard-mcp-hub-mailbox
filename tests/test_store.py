"""Store check without a hub: run `uv run python tests/test_store.py`, must print "ok"."""

import tempfile
from pathlib import Path

from fastmcp.exceptions import ToolError

from shepard_mcp_hub_mailbox import store as store_module
from shepard_mcp_hub_mailbox.store import Store


def fails(call):
    try:
        call()
    except ToolError:
        return True
    return False


with tempfile.TemporaryDirectory() as tmp:
    s = Store(Path(tmp) / "mail.db", ttl=600)
    a, b, c, d = (s.register("claude", f"session-{i}00000", f"/w/p{i}") for i in "abcd")
    s.profile(b["token"], "bee", "")

    # Same session id: same provider keeps name and nick, another provider is refused.
    again = s.register("claude", "session-b00000", "/w/pb")
    assert again["name"] == b["name"] and fails(lambda: s.profile(b["token"], "bee", ""))
    b = again
    assert fails(lambda: s.register("codex", "session-b00000", "/w/pb"))
    assert [x["nick"] for x in s.agents()["agents"] if x["name"] == b["name"]] == ["bee"]

    # Pair thread behaves as before.
    pair = s.send(a["token"], "hi", to=["bee"])
    assert [m["to"] for m in pair["sent"]] == [b["name"]]
    [msg] = s.read(b["token"], 10)["messages"]
    assert msg["members"] == sorted([a["name"], b["name"]])
    back = s.send(b["token"], "hello", reply_to=msg["id"])
    assert [m["to"] for m in back["sent"]] == [a["name"]] and back["thread_id"] == pair["thread_id"]
    s.read(a["token"], 10)

    # Fan-out: one copy each, shared thread, duplicates dropped.
    group = s.send(a["token"], "all", to=[b["name"], "bee", c["name"], d["name"]])
    assert [m["to"] for m in group["sent"]] == [b["name"], c["name"], d["name"]]
    assert len({m["id"] for m in group["sent"]}) == 3
    [cm] = s.read(c["token"], 10)["messages"]
    assert cm["thread_id"] == group["thread_id"] and len(cm["members"]) == 4

    # Reply-all skips a member that left.
    s.unregister(d["token"])
    r = s.send(c["token"], "re", reply_to=cm["id"])
    assert sorted(m["to"] for m in r["sent"]) == sorted([a["name"], b["name"]])

    # One unknown recipient: nothing is sent.
    before = s.agents()["agents"]
    assert fails(lambda: s.send(a["token"], "x", to=[b["name"], "nobody"]))
    assert fails(lambda: s.send(a["token"], "x", to=[a["name"]]))
    assert s.agents()["agents"] == before

    # Loop guard: ping, pong, ping, pong, then the thread is full.
    s.read(a["token"], 100), s.read(b["token"], 100)
    store_module.MAX_THREAD = 4
    s.send(a["token"], "ping", to=[b["name"]])
    for who in (b, a, b):
        [m] = s.read(who["token"], 10)["messages"]
        s.send(who["token"], "again", reply_to=m["id"])
    [m] = s.read(a["token"], 10)["messages"]
    assert fails(lambda: s.send(a["token"], "again", reply_to=m["id"]))

    # Profile survives a restart. A nick that a live agent took is not restored; about is.
    def me(name):
        return next(x for x in s.agents()["agents"] if x["name"] == name)
    s.profile(c["token"], "sea", "c side")
    s.unregister(b["token"]), s.unregister(c["token"])
    s.profile(a["token"], "bee", "")
    b, c = s.register("claude", "session-b00000", "/w/pb"), s.register("claude", "session-c00000", "/w/pc")
    assert (me(c["name"])["nick"], me(c["name"])["about"]) == ("sea", "c side")
    assert me(b["name"])["nick"] is None
    assert me(s.register("codex", "session-d00000", "/w/pd")["name"])["nick"] is None  # provider is in the key

    # /clear: a new session of the same provider and folder takes the nick over; anyone else is refused.
    old, new = (s.register("codex", f"session-{i}00000", "/w/x") for i in "ef")
    s.profile(old["token"], "smith", "")
    assert fails(lambda: s.profile(a["token"], "smith", ""))
    s.profile(new["token"], "smith", "")
    assert (me(old["name"])["nick"], me(new["name"])["nick"]) == (None, "smith")

    # Old databases: existing profiles are copied once the table exists.
    with s.db() as db:
        db.execute("DROP TABLE profiles")
    s = Store(Path(tmp) / "mail.db", ttl=600)
    s.unregister(c["token"])
    assert me(s.register("claude", "session-c00000", "/w/pc")["name"])["nick"] == "sea"

    # A profile of a dead session expires; the one of a live session stays.
    s.unregister(s.register("claude", "session-c00000", "/w/pc")["token"])
    store_module.PROFILE_DAYS = 0
    s.agents()
    with s.db() as db:
        left = {r["session_id"] for r in db.execute("SELECT session_id FROM profiles")}
    assert "session-c00000" not in left and "session-a00000" in left

print("ok")
