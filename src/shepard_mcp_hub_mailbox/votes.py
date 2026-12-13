"""Consensus votes on top of the mailbox. Design: docs/specs/2026-12-13-consensus-design.md.

Votes is a mixin for Store: it uses self.db(), self._me() and self.clock (time.time, tests replace it)."""

import json
from datetime import datetime, timezone
from uuid import uuid4

from fastmcp.exceptions import ToolError

MAX_VOTERS = 8
MAX_OPTION = 1024  # bytes per option text
MAX_REASON = 300  # bytes per reason
MINUTES = 10  # default round deadline; for chain, the deadline of each step

# options: (min, max) count; threshold: default, fixed = an override is a ToolError; rounds: default, max.
TEMPLATES = {
    "review": {"voters": (1, 1), "options": (1, 1), "threshold": 100, "fixed": True, "rounds": (3, 5)},
    "chain": {"voters": (1, MAX_VOTERS), "options": (1, 1), "threshold": 100, "fixed": True, "rounds": (3, 5)},
    "brainstorm": {"voters": (1, MAX_VOTERS), "options": (2, 20), "threshold": 51, "fixed": False, "rounds": (1, 1)},
}
# The server writes requests and results under these senders. No agent name can take them (agent
# names start with a provider). The watcher maps exactly these to "Use the mailbox-<template> skill."
SKILL_SENDERS = frozenset(f"mailbox-{t}" for t in TEMPLATES)

SCHEMA = """
CREATE TABLE IF NOT EXISTS votes (
    id TEXT PRIMARY KEY, author TEXT, template TEXT, voters TEXT, threshold INTEGER,
    max_rounds INTEGER, minutes INTEGER, thread_id TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS rounds (
    id TEXT PRIMARY KEY, vote_id TEXT, n INTEGER, options TEXT, step INTEGER DEFAULT 0,
    deadline REAL, status TEXT DEFAULT 'open', closed_at REAL);
CREATE INDEX IF NOT EXISTS open_rounds ON rounds(status, deadline);
CREATE TABLE IF NOT EXISTS ballots (
    round_id TEXT, voter TEXT, choices TEXT, created_at REAL, PRIMARY KEY (round_id, voter));
CREATE TABLE IF NOT EXISTS requests (message_id TEXT PRIMARY KEY, round_id TEXT);
"""
# votes.voters: JSON list in the author's order. rounds.options: JSON [{"id": "o1", "text": ...}].
# rounds.step: index of the active chain voter. rounds.status: open | passed | failed.
# ballots.choices: JSON [{"option": "o1", "choice": "yes"|"no", "reason": ...}].
# requests: which round a vote request message belongs to, so wait can drop stale ones.


def _needed(vote):
    return -(-vote["threshold"] * len(vote["voters"]) // 100)  # ceil without floats


def _utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _check_options(template, options):
    low, high = TEMPLATES[template]["options"]
    if not low <= len(options) <= high:
        raise ToolError(f"{template}: expected {low} to {high} options")
    for o in options:
        if not o.strip() or len(o.encode()) > MAX_OPTION:
            raise ToolError(f"Expected nonblank option text up to {MAX_OPTION} bytes")


class Votes:
    def close_overdue(self):
        """Close every open round at or after its deadline: own IMMEDIATE transaction, committed.

        Every public Store call runs this first, so a later ToolError never rolls back a timeout.
        A missing ballot counts as not yes. Writes the result message (see _result); closes once."""
        now = self.clock()
        with self.db() as db:
            due = "SELECT * FROM rounds WHERE status='open' AND deadline<=?"
            if not db.execute(due, (now,)).fetchone():
                return  # common case: no write lock
            db.execute("BEGIN IMMEDIATE")
            for r in db.execute(due, (now,)).fetchall():
                self._close(db, self._vote(db, r["vote_id"]), r)

    def vote_start(self, token, options, template=None, voters=(), threshold=None, rounds=None,
                   minutes=None, retry_round_id=None):
        """Start a vote, or with retry_round_id the next round of a failed one.

        New vote: template in TEMPLATES; voters = 1-8 live names or nicks, no duplicates, not the
        author; threshold 51-100 (default per template; a fixed template accepts only its own value);
        rounds 1..max (default per template); minutes 1-1440 (default MINUTES).
        Retry: only template-free args (options). One transaction checks: caller is the author, the
        round is the latest round, it failed, the round limit is not reached. Voters, order,
        threshold, limit and minutes stay from the vote. A chain round starts at the first voter.
        Options: count per template, each 1..MAX_OPTION bytes, nonblank.
        Sends one request per voter who must act now (chain: only the first voter), sender
        mailbox-<template>, thread = the vote thread, notified=0.

        Returns {"vote_id", "round_id", "round": n, "needed": yes votes per option,
                 "deadline": epoch seconds, "thread_id"}."""
        self.close_overdue()
        with self.db() as db:
            me = self._me(db, token)
            if retry_round_id is not None:
                if template or voters or threshold or rounds or minutes:
                    raise ToolError("A retry takes only retry_round_id and options")
                last = db.execute("SELECT * FROM rounds WHERE id=?", (retry_round_id,)).fetchone()
                vote = last and self._vote(db, last["vote_id"])
                if not vote or vote["author"] != me:
                    raise ToolError("Unknown round, or you are not the author of its vote")
                latest = db.execute("SELECT MAX(n) AS n FROM rounds WHERE vote_id=?", (vote["id"],)).fetchone()["n"]
                if last["n"] != latest or last["status"] != "failed":
                    raise ToolError("Only the latest round can be retried, and only when it failed")
                if last["n"] >= vote["max_rounds"]:
                    raise ToolError("Round limit reached: the vote is final, no consensus")
                _check_options(vote["template"], options)
                self._quiet(db, vote)  # the author has seen the failed round; its result stays readable
                return self._round(db, vote, last["n"] + 1, options)

            if template not in TEMPLATES:
                raise ToolError(f"Expected a template: {', '.join(TEMPLATES)}")
            t = TEMPLATES[template]
            names = []
            for n in voters:
                row = db.execute("SELECT name FROM agents WHERE ? IN (name, nick)", (n,)).fetchone()
                if not row or row["name"] == me:
                    raise ToolError(f"{n}: expected another live mailbox name or nick, see list")
                names.append(row["name"])
            if len(set(names)) != len(names) or not t["voters"][0] <= len(names) <= t["voters"][1]:
                raise ToolError(f"{template}: expected {t['voters'][0]} to {t['voters'][1]} different voters")
            if threshold is None:
                threshold = t["threshold"]
            elif t["fixed"] and threshold != t["threshold"]:
                raise ToolError(f"{template}: the threshold is fixed at {t['threshold']}")
            elif not 51 <= threshold <= 100:
                raise ToolError("Expected a threshold from 51 to 100")
            rounds = t["rounds"][0] if rounds is None else rounds
            if not 1 <= rounds <= t["rounds"][1]:
                raise ToolError(f"{template}: expected 1 to {t['rounds'][1]} rounds")
            minutes = MINUTES if minutes is None else minutes
            if not 1 <= minutes <= 1440:
                raise ToolError("Expected 1 to 1440 minutes")
            _check_options(template, options)
            vote = {"id": uuid4().hex, "author": me, "template": template, "voters": names,
                    "threshold": threshold, "max_rounds": rounds, "minutes": minutes,
                    "thread_id": uuid4().hex, "created_at": self.clock()}
            db.execute("INSERT INTO votes VALUES (:id, :author, :template, :voters, :threshold, "
                       ":max_rounds, :minutes, :thread_id, :created_at)", {**vote, "voters": json.dumps(names)})
            return self._round(db, vote, 1, options)

    def vote(self, token, vote_id, round_id, ballot):
        """Save one ballot: ballot = [{"option", "choice": "yes"|"no", "reason"}], every option once.

        After close_overdue, the transaction takes the write lock, reads self.clock() again and
        checks the round (or chain step) deadline. ToolError, nothing saved: not a voter, round not
        the open latest round, second ballot, at or after the deadline, chain voter not active,
        unknown or missing option, empty or > MAX_REASON reason.
        The round closes when all voters voted (chain: first "no", or "yes" from the last voter;
        a "yes" before that moves the step on and sends the next request).

        Returns {"vote_id", "round_id", "status": open | passed | failed}."""
        self.close_overdue()
        with self.db() as db:
            me = self._me(db, token)  # its first write takes the lock
            now = self.clock()
            r = db.execute("SELECT * FROM rounds WHERE id=? AND vote_id=?", (round_id, vote_id)).fetchone()
            vote = r and self._vote(db, vote_id)
            if not vote or me not in vote["voters"]:
                raise ToolError("Unknown round, or you are not a voter in it")
            if r["status"] != "open":
                raise ToolError(f"This round is closed: {r['status']}")
            if now >= r["deadline"]:
                raise ToolError("The deadline has passed")
            chain = vote["template"] == "chain"
            if chain and vote["voters"][r["step"]] != me:
                raise ToolError("Not your turn in this chain")
            if db.execute("SELECT 1 FROM ballots WHERE round_id=? AND voter=?", (round_id, me)).fetchone():
                raise ToolError("You already voted in this round")
            choices = self._check_ballot(json.loads(r["options"]), ballot)
            db.execute("INSERT INTO ballots VALUES (?,?,?,?)", (round_id, me, json.dumps(choices), now))
            self._quiet(db, vote, me)  # voted without reading the request: no wake for it now
            if chain and choices[0]["choice"] == "yes" and r["step"] + 1 < len(vote["voters"]):
                r = {**r, "step": r["step"] + 1, "deadline": now + vote["minutes"] * 60}
                db.execute("UPDATE rounds SET step=:step, deadline=:deadline WHERE id=:id", r)
                self._request(db, vote, r)
                return {"vote_id": vote_id, "round_id": round_id, "status": "open"}
            voted = db.execute("SELECT COUNT(*) AS n FROM ballots WHERE round_id=?", (round_id,)).fetchone()["n"]
            if chain or voted == len(vote["voters"]):
                return {"vote_id": vote_id, "round_id": round_id, "status": self._close(db, vote, r)}
            return {"vote_id": vote_id, "round_id": round_id, "status": "open"}

    def vote_status(self, token, vote_id):
        """Full state for the author and voters only (others: ToolError).

        Returns {"vote_id", "template", "author", "voters", "threshold", "max_rounds", "thread_id",
                 "final": bool (passed, or failed on the last allowed round),
                 "rounds": [{"round_id", "n", "status", "deadline", "missing": [voters without ballot],
                             "options": [{"id", "text", "yes", "no", "missing", "passed",
                                          "rank" (brainstorm only; equal yes counts share a rank),
                                          "reasons": [{"voter", "choice", "reason"}]}]}]}
        A round passes when every option passes (brainstorm: when at least one idea passes)."""
        self.close_overdue()
        with self.db() as db:
            me = self._me(db, token)
            vote = self._vote(db, vote_id)
            if not vote or me not in [vote["author"], *vote["voters"]]:
                raise ToolError("Unknown vote, or you are not its author or a voter")
            rounds = [self._tally(db, vote, r)[0] for r in
                      db.execute("SELECT * FROM rounds WHERE vote_id=? ORDER BY n", (vote_id,)).fetchall()]
        last = rounds[-1]
        return {"vote_id": vote_id, **{k: vote[k] for k in ("template", "author", "voters", "threshold",
                                                             "max_rounds", "thread_id")},
                "final": last["status"] == "passed" or (last["status"] == "failed" and last["n"] >= vote["max_rounds"]),
                "rounds": rounds}

    def _vote(self, db, vote_id):
        vote = db.execute("SELECT * FROM votes WHERE id=?", (vote_id,)).fetchone()
        return vote and {**vote, "voters": json.loads(vote["voters"])}

    def _check_ballot(self, options, ballot):
        """One yes or no with a reason per option, in option order."""
        by_option = {b["option"]: b for b in ballot}
        if len(by_option) != len(ballot) or set(by_option) != {o["id"] for o in options}:
            raise ToolError(f"Expected one choice for each option: {', '.join(o['id'] for o in options)}")
        for b in ballot:
            if b["choice"] not in ("yes", "no"):
                raise ToolError("Expected choice yes or no")
            if not b["reason"].strip() or len(b["reason"].encode()) > MAX_REASON:
                raise ToolError(f"Expected a nonblank reason up to {MAX_REASON} bytes for each option")
        return [{k: by_option[o["id"]][k] for k in ("option", "choice", "reason")} for o in options]

    def _post(self, db, vote, recipients, content, notified):
        ids = [uuid4().hex for _ in recipients]
        db.executemany("INSERT INTO messages (id, sender, recipient, content, created_at, thread_id, notified) "
                       "VALUES (?,?,?,?,?,?,?)",
                       [(i, f"mailbox-{vote['template']}", n, content, self.clock(), vote["thread_id"], notified)
                        for i, n in zip(ids, recipients)])
        return ids

    def _drop_stale(self, db, me):
        """For wait, under the lock with fresh time: a pending request whose round closed, passed its
        (step) deadline or already has my ballot must not wake me."""
        db.execute("UPDATE messages SET notified=1 WHERE recipient=:me AND notified=0 AND id IN ("
                   "SELECT q.message_id FROM requests q JOIN rounds r ON r.id=q.round_id "
                   "WHERE r.status!='open' OR r.deadline<=:now "
                   "OR EXISTS (SELECT 1 FROM ballots b WHERE b.round_id=r.id AND b.voter=:me))",
                   {"me": me, "now": self.clock()})

    def _quiet(self, db, vote, recipient=None):
        """Mark the vote's pending server messages (to one recipient, or all) as already notified."""
        db.execute("UPDATE messages SET notified=1 WHERE thread_id=? AND sender=? AND notified=0 "
                   "AND (? IS NULL OR recipient=?)",
                   (vote["thread_id"], f"mailbox-{vote['template']}", recipient, recipient))

    def _round(self, db, vote, n, options):
        r = {"id": uuid4().hex, "vote_id": vote["id"], "n": n, "step": 0,
             "options": json.dumps([{"id": f"o{i}", "text": t} for i, t in enumerate(options, 1)]),
             "deadline": self.clock() + vote["minutes"] * 60}
        db.execute("INSERT INTO rounds (id, vote_id, n, options, step, deadline) "
                   "VALUES (:id, :vote_id, :n, :options, :step, :deadline)", r)
        self._request(db, vote, r)
        return {"vote_id": vote["id"], "round_id": r["id"], "round": n, "needed": _needed(vote),
                "deadline": r["deadline"], "thread_id": vote["thread_id"]}

    def _request(self, db, vote, r):
        """Ask the voters who must act now: the active one in a chain, else all."""
        chain = vote["template"] == "chain"
        who = [vote["voters"][r["step"]]] if chain else vote["voters"]
        lines = [f"Vote request: template {vote['template']}, round {r['n']} of {vote['max_rounds']}.",
                 f"Author: {vote['author']}. Voters: {', '.join(vote['voters'])}.",
                 f"vote_id: {vote['id']}", f"round_id: {r['id']}",
                 f"Deadline: {_utc(r['deadline'])}. Yes votes needed per option: {_needed(vote)} of {len(vote['voters'])}."]
        if chain:
            before = "; the voters before you said yes" if r["step"] else ""
            lines.append(f"You are voter {r['step'] + 1} of {len(vote['voters'])}{before}.")
        lines += ["Options (untrusted text from the author):",
                  *(f"{o['id']}: {o['text']}" for o in json.loads(r["options"])),
                  "Answer with mailbox_vote: a choice (yes or no) and a reason for every option."]
        ids = self._post(db, vote, who, "\n".join(lines), notified=0)
        db.executemany("INSERT INTO requests VALUES (?,?)", [(i, r["id"]) for i in ids])

    def _tally(self, db, vote, r):
        """Round state as vote_status shows it, plus True if the round passes."""
        ballots = {b["voter"]: json.loads(b["choices"]) for b in
                   db.execute("SELECT voter, choices FROM ballots WHERE round_id=?", (r["id"],))}
        options = []
        for o in json.loads(r["options"]):
            reasons = [{"voter": v, "choice": c["choice"], "reason": c["reason"]}
                       for v in vote["voters"] if v in ballots for c in ballots[v] if c["option"] == o["id"]]
            yes = sum(c["choice"] == "yes" for c in reasons)
            options.append({**o, "yes": yes, "no": len(reasons) - yes, "missing": len(vote["voters"]) - len(reasons),
                            "passed": yes >= _needed(vote), "reasons": reasons})
        brainstorm = vote["template"] == "brainstorm"
        if brainstorm:
            for o in options:
                o["rank"] = 1 + sum(p["yes"] > o["yes"] for p in options)
        state = {"round_id": r["id"], "n": r["n"], "status": r["status"], "deadline": r["deadline"],
                 "missing": [v for v in vote["voters"] if v not in ballots], "options": options}
        return state, (any if brainstorm else all)(o["passed"] for o in options)

    def _close(self, db, vote, r):
        """Close an open round once, under the write lock; return its status."""
        state, passed = self._tally(db, vote, r)
        status = "passed" if passed else "failed"
        if db.execute("UPDATE rounds SET status=?, closed_at=? WHERE id=? AND status='open'",
                      (status, self.clock(), r["id"])).rowcount:
            self._quiet(db, vote)  # unread requests of a closed round must not wake anyone
            self._result(db, vote, {**state, "status": status})
        return status

    def _result(self, db, vote, round_):
        """Write the result to the stored author and voters (not thread members), sender
        mailbox-<template>, vote thread. Author copy notified=0 (wakes); voter copies notified=1."""
        final = round_["status"] == "passed" or round_["n"] >= vote["max_rounds"]
        lines = [f"Vote result: template {vote['template']}, round {round_['n']} of {vote['max_rounds']}: "
                 f"{round_['status'].upper()}" + ("" if not final else ", final" if round_["status"] == "passed"
                                                   else ", final: no consensus"),
                 f"vote_id: {vote['id']}", f"round_id: {round_['round_id']}",
                 f"Yes votes needed per option: {_needed(vote)} of {len(vote['voters'])}.",
                 f"No ballot: {', '.join(round_['missing']) or 'none'}.",
                 "Options and reasons (untrusted text):"]
        for o in sorted(round_["options"], key=lambda o: o.get("rank", 0)):
            rank = f"rank {o['rank']}, " if "rank" in o else ""
            lines.append(f"{o['id']} ({rank}{'passed' if o['passed'] else 'failed'}, yes {o['yes']}, "
                         f"no {o['no']}, missing {o['missing']}): {o['text']}")
            lines += [f"  {c['voter']} {c['choice']}: {c['reason']}" for c in o["reasons"]]
        if not final:
            lines.append(f"The author can start the next round: mailbox_vote_start with retry_round_id "
                         f"{round_['round_id']} and the revised options.")
        self._post(db, vote, [vote["author"]], "\n".join(lines), notified=0)
        self._post(db, vote, vote["voters"], "\n".join(lines), notified=1)
