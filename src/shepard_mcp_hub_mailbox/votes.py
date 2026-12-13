"""Consensus votes on top of the mailbox. Design: docs/specs/2026-12-13-consensus-design.md.

Votes is a mixin for Store: it uses self.db(), self._me() and self.clock (time.time, tests replace it).
CONTRACT ONLY for now: shapes and errors are fixed here, the bodies come next."""

from fastmcp.exceptions import ToolError  # noqa: F401  (the bodies raise it)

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
"""
# votes.voters: JSON list in the author's order. rounds.options: JSON [{"id": "o1", "text": ...}].
# rounds.step: index of the active chain voter. rounds.status: open | passed | failed.
# ballots.choices: JSON [{"option": "o1", "choice": "yes"|"no", "reason": ...}].


class Votes:
    def close_overdue(self):
        """Close every open round at or after its deadline: own IMMEDIATE transaction, committed.

        Every public Store call runs this first, so a later ToolError never rolls back a timeout.
        A missing ballot counts as not yes. Writes the result message (see _result); closes once."""
        raise NotImplementedError

    def vote_start(self, token, options, template=None, voters=(), threshold=None, rounds=None,
                   minutes=None, retry_round_id=None):
        """Start a vote, or with retry_round_id the next round of a failed one.

        New vote: template in TEMPLATES; voters = 1-8 live names or nicks, no duplicates, not the
        author; threshold 51-100 (default per template; override on a fixed template: ToolError);
        rounds 1..max (default per template); minutes 1-1440 (default MINUTES).
        Retry: only template-free args (options). One transaction checks: caller is the author, the
        round is the latest round, it failed, the round limit is not reached. Voters, order,
        threshold, limit and minutes stay from the vote. A chain round starts at the first voter.
        Options: count per template, each 1..MAX_OPTION bytes, nonblank.
        Sends one request per voter who must act now (chain: only the first voter), sender
        mailbox-<template>, thread = the vote thread, notified=0.

        Returns {"vote_id", "round_id", "round": n, "needed": yes votes per option,
                 "deadline": epoch seconds, "thread_id"}."""
        raise NotImplementedError

    def vote(self, token, vote_id, round_id, ballot):
        """Save one ballot: ballot = [{"option", "choice": "yes"|"no", "reason"}], every option once.

        After close_overdue, the transaction takes the write lock, reads self.clock() again and
        checks the round (or chain step) deadline. ToolError, nothing saved: not a voter, round not
        the open latest round, second ballot, at or after the deadline, chain voter not active,
        unknown or missing option, empty or > MAX_REASON reason.
        The round closes when all voters voted (chain: first "no", or "yes" from the last voter;
        a "yes" before that moves the step on and sends the next request).

        Returns {"vote_id", "round_id", "status": open | passed | failed}."""
        raise NotImplementedError

    def vote_status(self, token, vote_id):
        """Full state for the author and voters only (others: ToolError).

        Returns {"vote_id", "template", "author", "voters", "threshold", "max_rounds", "thread_id",
                 "final": bool (passed, or failed on the last allowed round),
                 "rounds": [{"round_id", "n", "status", "deadline", "missing": [voters without ballot],
                             "options": [{"id", "text", "yes", "no", "missing", "passed",
                                          "rank" (brainstorm only; equal yes counts share a rank),
                                          "reasons": [{"voter", "choice", "reason"}]}]}]}
        A round passes when every option passes (brainstorm: when at least one idea passes)."""
        raise NotImplementedError

    def _result(self, db, vote, round_):
        """Write the result to the stored author and voters (not thread members), sender
        mailbox-<template>, vote thread. Author copy notified=0 (wakes); voter copies notified=1."""
        raise NotImplementedError
