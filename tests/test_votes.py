"""Consensus checks without a hub: run `uv run python tests/test_votes.py`, must print "ok"."""

import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fastmcp.exceptions import ToolError

from shepard_mcp_hub_mailbox.store import Store


def fails(call):
    try:
        call()
    except ToolError:
        return True
    return False


def ballot(*choices):
    return [{"option": f"o{i}", "choice": choice, "reason": f"reason {i}"}
            for i, choice in enumerate(choices, 1)]


def cast(who, start, *choices):
    return s.vote(who["token"], start["vote_id"], start["round_id"], ballot(*choices))["status"]


def status(start):
    return s.vote_status(a["token"], start["vote_id"])


def check_mail(start, template, requests, results=(), wake=None):
    # Inspect the thread without a public call that could close a round or mark mail read.
    with s.db() as db:
        rows = db.execute("SELECT sender, recipient, notified, unread FROM messages WHERE thread_id=?",
                          (start["thread_id"],)).fetchall()
    expected = [who["name"] for who in [*requests, *results]]
    assert sorted(m["recipient"] for m in rows) == sorted(expected)
    assert all(m["sender"] == f"mailbox-{template}" and m["unread"] == 1 for m in rows)
    if wake is not None:  # who would be woken now
        assert sorted(m["recipient"] for m in rows if not m["notified"]) == sorted(w["name"] for w in wake)


with tempfile.TemporaryDirectory() as tmp:
    s = Store(Path(tmp) / "mail.db", ttl=3600)
    now = 1_800_000_000
    s.clock = lambda: now
    a, b, c, d = (s.register("claude", f"session-{i}00000", f"/w/p{i}") for i in "abcd")
    s.profile(b["token"], "bee", "")

    # A review request has no author copy. The result must still reach the author.
    review = s.vote_start(a["token"], ["draft"], template="review", voters=["bee"])
    assert review["needed"] == 1 and review["deadline"] == now + 600
    check_mail(review, "review", [b], wake=[b])
    assert fails(lambda: s.vote_status(c["token"], review["vote_id"]))
    assert fails(lambda: cast(a, review, "yes"))
    assert cast(b, review, "yes") == "passed"
    check_mail(review, "review", [b], [a, b], wake=[a])
    assert status(review)["final"]
    assert fails(lambda: s.vote_start(a["token"], ["revision"], retry_round_id=review["round_id"]))

    # The first voter stops the chain. Even voters who got no request get a silent result.
    chain = s.vote_start(a["token"], ["v1"], template="chain", voters=[c["name"], "bee"], minutes=1)
    check_mail(chain, "chain", [c])
    assert fails(lambda: cast(b, chain, "yes"))
    assert cast(c, chain, "no") == "failed"
    check_mail(chain, "chain", [c], [a, b, c], wake=[a])
    assert status(chain)["rounds"][0]["missing"] == [b["name"]]

    # A revision restarts the chain in the original order. Each step has its own minute.
    revised = s.vote_start(a["token"], ["v2"], retry_round_id=chain["round_id"])
    assert revised["deadline"] == now + 60 and revised["needed"] == 2
    check_mail(revised, "chain", [c, c], [a, b, c], wake=[c])
    assert fails(lambda: cast(b, revised, "yes"))
    now += 40
    assert cast(c, revised, "yes") == "open"
    check_mail(revised, "chain", [c, c, b], [a, b, c], wake=[b])
    with s.db() as db:  # only a later voter hears that earlier voters said yes
        said = {m["recipient"]: "said yes" in m["content"] for m in db.execute(
            "SELECT recipient, content FROM messages WHERE thread_id=? AND sender='mailbox-chain' "
            "AND content LIKE 'Vote request%' AND content LIKE '%v2%'", (revised["thread_id"],))}
    assert said == {c["name"]: False, b["name"]: True}
    assert status(revised)["rounds"][-1]["deadline"] == now + 60
    now += 40
    assert cast(b, revised, "yes") == "passed"
    check_mail(revised, "chain", [c, c, b], [a, b, c] * 2, wake=[a])
    assert status(revised)["final"]

    # A second ballot must fail while other voters can still vote.
    voters = [b["name"], c["name"], d["name"]]
    ideas = s.vote_start(a["token"], ["one", "two", "three"], template="brainstorm", voters=voters)
    assert ideas["needed"] == 2
    check_mail(ideas, "brainstorm", [b, c, d], wake=[b, c, d])
    assert fails(lambda: cast(b, ideas, "yes", "yes"))
    assert cast(b, ideas, "yes", "yes", "no") == "open"
    check_mail(ideas, "brainstorm", [b, c, d], wake=[c, d])
    assert fails(lambda: cast(b, ideas, "no", "no", "yes"))
    assert cast(c, ideas, "no", "yes", "yes") == "open"
    check_mail(ideas, "brainstorm", [b, c, d], wake=[d])
    assert cast(d, ideas, "no", "no", "no") == "passed"
    check_mail(ideas, "brainstorm", [b, c, d], [a, b, c, d], wake=[a])
    [done] = s.vote_status(b["token"], ideas["vote_id"])["rounds"]
    scores = {o["text"]: (o["yes"], o["no"], o["rank"], o["passed"]) for o in done["options"]}
    assert scores == {"one": (1, 2, 2, False), "two": (2, 1, 1, True), "three": (1, 2, 2, False)}

    # 67% of three requires three. Two yes votes and a missing ballot must fail.
    late = s.vote_start(a["token"], ["x", "y"], template="brainstorm", voters=voters, threshold=67)
    assert late["needed"] == 3
    assert cast(b, late, "yes", "no") == "open"
    assert cast(c, late, "yes", "no") == "open"
    now = late["deadline"] + 1
    assert fails(lambda: cast(d, late, "yes", "yes"))
    # No sweep between the error and the DB check. A rollback would lose the result.
    check_mail(late, "brainstorm", [b, c, d], [a, b, c, d], wake=[a])
    [expired] = status(late)["rounds"]
    assert expired["status"] == "failed" and expired["missing"] == [d["name"]]
    x = next(o for o in expired["options"] if o["text"] == "x")
    assert (x["yes"], x["no"], x["missing"], x["passed"]) == (2, 0, 1, False)
    check_mail(late, "brainstorm", [b, c, d], [a, b, c, d])

    # Both callers retry the same failed round. Only one can create a new request.
    first = s.vote_start(a["token"], ["original"], template="review", voters=["bee"], rounds=2)
    assert cast(b, first, "no") == "failed"
    history = status(first)
    assert not history["final"]
    assert fails(lambda: s.vote_start(b["token"], ["edit"], retry_round_id=first["round_id"]))
    ready = Barrier(2)

    def retry():
        ready.wait(timeout=5)
        try:
            return s.vote_start(a["token"], ["edit"], retry_round_id=first["round_id"])
        except ToolError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(retry) for _ in range(2)]
        [second] = [result for job in attempts if (result := job.result()) is not None]
    assert second["vote_id"] == first["vote_id"] and second["thread_id"] == first["thread_id"]
    assert second["round"] == 2 and second["round_id"] != first["round_id"]
    check_mail(second, "review", [b, b], [a, b])
    old, new = status(second)["rounds"]
    assert old == history["rounds"][0] and old["options"][0]["text"] == "original"
    assert old["options"][0]["reasons"] == [{"voter": b["name"], "choice": "no", "reason": "reason 1"}]
    assert new["options"][0]["text"] == "edit" and new["missing"] == [b["name"]]
    assert fails(lambda: cast(b, first, "yes"))
    assert cast(b, second, "no") == "failed"
    assert status(second)["final"]
    for previous in (first, second):
        assert fails(lambda: s.vote_start(a["token"], ["again"], retry_round_id=previous["round_id"]))

    # The deadline arrives between the committed sweep and the ballot transaction.
    race = s.vote_start(a["token"], ["proposal"], template="review", voters=["bee"])
    sweep = s.close_overdue

    def sweep_then_advance():
        global now
        sweep()
        now = race["deadline"]

    with patch.object(s, "close_overdue", sweep_then_advance):
        assert fails(lambda: cast(b, race, "yes"))
    assert now == race["deadline"]
    with s.db() as db:
        assert not db.execute("SELECT 1 FROM ballots WHERE round_id=?", (race["round_id"],)).fetchone()
    check_mail(race, "review", [b], wake=[b])
    s.close_overdue()
    check_mail(race, "review", [b], [a, b], wake=[a])
    assert status(race)["rounds"][0]["status"] == "failed"
    check_mail(race, "review", [b], [a, b])

    # Bad input changes nothing.
    assert fails(lambda: s.vote_start(a["token"], ["p"], template="review", voters=["bee"], retry_round_id=""))
    assert fails(lambda: s.vote_start(a["token"], ["p"], template="review", voters=["bee"], threshold=60))
    assert fails(lambda: s.vote_start(a["token"], ["p"], template="chain", voters=["bee", "bee"]))
    assert fails(lambda: s.vote_start(a["token"], ["p"], template="review", voters=[a["name"]]))
    assert fails(lambda: s.vote_start(a["token"], ["only one"], template="brainstorm", voters=["bee"]))
    assert fails(lambda: s.vote_start(a["token"], ["x" * 1025], template="review", voters=["bee"]))
    assert fails(lambda: s.vote_start(a["token"], ["p", "q"], template="brainstorm", voters=["bee"], rounds=2))
    bad = s.vote_start(a["token"], ["p", "q"], template="brainstorm", voters=["bee"])
    for wrong in ([{"option": "o1", "choice": "yes", "reason": "r"}],
                  ballot("yes", "yes") + [{"option": "o9", "choice": "yes", "reason": "r"}],
                  [{**x, "option": "o1"} for x in ballot("yes", "no")],
                  [{**x, "reason": "é" * 151} for x in ballot("yes", "no")],
                  [{**x, "reason": " "} for x in ballot("yes", "no")]):
        assert fails(lambda: s.vote(b["token"], bad["vote_id"], bad["round_id"], wrong))
    assert status(bad)["rounds"][0]["missing"] == [b["name"]]


    # Watcher with ack: mail stays pending until acked; stale requests never wake.
    s.read(b["token"], 100)
    busy = s.vote_start(a["token"], ["p"], template="review", voters=["bee"])
    [h] = s.wait(b["token"], 1, ack=[])["messages"]
    assert s.wait(b["token"], 1, ack=[])["messages"] == [h]  # busy agent, not acked: comes back
    now = busy["deadline"]  # round closes while the agent is busy
    assert s.wait(b["token"], 1, ack=[])["messages"] == []
    mail = s.send(a["token"], "plain", to=["bee"])["sent"][0]["id"]
    assert [m["id"] for m in s.wait(b["token"], 1, ack=[])["messages"]] == [mail]
    assert s.wait(b["token"], 1, ack=[mail])["messages"] == []  # acked: told once
    old = s.send(a["token"], "old style", to=["bee"])["sent"][0]["id"]
    assert [m["id"] for m in s.wait(b["token"], 1)["messages"]] == [old]
    assert s.wait(b["token"], 1)["messages"] == []  # no ack: told on return

    # The request deadline passes between the sweep and the wait query.
    edge = s.vote_start(a["token"], ["p"], template="review", voters=["bee"])
    sweep = s.close_overdue

    def sweep_then_expire():
        global now
        sweep()
        now = edge["deadline"]

    with patch.object(s, "close_overdue", sweep_then_expire):
        assert s.wait(b["token"], 1, ack=[])["messages"] == []

    # Delivery through wait: retry request, next chain step, author result. Ids by round and recipient.
    def told(who):
        got = s.wait(who["token"], 1, ack=[])["messages"]
        s.wait(who["token"], 1, ack=[m["id"] for m in got]) if got else None
        return [m["id"] for m in got]

    def request_ids(start):
        with s.db() as db:
            return {r["recipient"]: r["id"] for r in db.execute(
                "SELECT m.id, m.recipient FROM messages m JOIN requests q ON q.message_id=m.id "
                "WHERE q.round_id=?", (start["round_id"],))}

    for who in (a, b, c):
        told(who), s.read(who["token"], 100)
    one = s.vote_start(a["token"], ["v1"], template="chain", voters=[c["name"], "bee"])
    assert told(c) == [request_ids(one)[c["name"]]]
    assert cast(c, one, "no") == "failed"
    assert len(told(a)) == 1 and told(b) == [] and told(c) == []  # result: only the author wakes
    two = s.vote_start(a["token"], ["v2"], retry_round_id=one["round_id"])
    assert told(c) == [request_ids(two)[c["name"]]] and told(b) == []
    assert cast(c, two, "yes") == "open"
    assert told(b) == [request_ids(two)[b["name"]]] and told(c) == []
    assert cast(b, two, "yes") == "passed"
    [result] = told(a)
    assert f"round_id: {two['round_id']}" in s.read(a["token"], 1, result)["messages"][0]["content"]

    # 101 pending messages drain in two batches that fit the ack limit.
    for _ in range(101):
        s.send(a["token"], "x", to=["bee"])
    first = s.wait(b["token"], 1, ack=[])["messages"]
    second = s.wait(b["token"], 1, ack=[m["id"] for m in first])["messages"]
    assert (len(first), len(second)) == (100, 1)
    assert s.wait(b["token"], 1, ack=[m["id"] for m in second])["messages"] == []
print("ok")
