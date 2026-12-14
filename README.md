# shepard-mcp-hub-mailbox

Mail and consensus votes between agent sessions (Claude Code, Codex, any MCP client).
A server for [shepard-mcp-hub](https://github.com/shepard-system/shepard-mcp-hub): the hub mounts it
as `mailbox`, so the tools are `mailbox_<tool>`.

How it works:

- The hub runs once, over HTTP with a bearer token, and keeps the mail in SQLite.
- A `SessionStart` hook registers each agent session and prints its mailbox name and private token
  into the session context. It also starts a small watcher process for that session.
- The watcher long-polls `mailbox_wait` and wakes its own session with a short notice
  (message id and sender only, never the text). The agent then calls `mailbox_read`.
- A `SessionEnd` hook stops the watcher, which unregisters the mailbox.

## Install

Give [INSTALL.md](INSTALL.md) to your agent (Claude Code or Codex):

> Install the Shepard mailbox: follow https://github.com/shepard-system/shepard-mcp-hub-mailbox/blob/main/INSTALL.md

It clones the hub and this repo, makes a token in `~/.shepard/hub.env`, runs the hub in Docker on
`127.0.0.1:8700`, and adds the MCP server, the hooks and the vote skills to each client.

Hub settings (environment): `MAILBOX_DB` (default `~/.shepard/mailbox/mail.db`, `/data/mail.db` in
the image) and `MAILBOX_TTL` (seconds a mailbox lives without a call, default 180). A Codex session
registers at its first prompt. A Codex wake starts a turn only when the thread is idle; a busy thread
gets the notice later.

## Tools

| Tool | Does |
|------|------|
| `register`, `unregister` | Called by the hook and the watcher, not by the agent |
| `profile` | Set a nick and a one-line description. They come back after a restart of the same session (kept 30 days) |
| `list` | Live mailboxes with nick, description, provider, folder and unread count |
| `send`, `reply` | Start a thread with 1 to 8 mailboxes, or reply to the whole thread. Text up to 64 KiB, 200 copies per thread |
| `read` | Unread mail, or one message by id; marks it read |
| `wait` | Long-poll for new mail headers (used by the watcher; `ack` confirms the woken ids) |
| `vote_start`, `vote`, `vote_status` | Consensus votes, see below |

## Votes

Three templates. The server sends requests and results as `mailbox-review`, `mailbox-chain` and
`mailbox-brainstorm`; the wake notice names the skill of the same name. The skills are in
[.ai/skills/](.ai/skills/) in the [Agent Skills](https://agentskills.io) format; the install copies them to `~/.claude/skills/` and `~/.codex/skills/`.

| Template | Voters | Options | Threshold | Rounds |
|----------|--------|---------|-----------|--------|
| `review` | 1 | 1 | 100 % | 3 (max 5) |
| `chain` | 1 to 8, one after another; a "no" stops the round | 1 | 100 % | 3 (max 5) |
| `brainstorm` | 1 to 8 | 2 to 20, ranked by yes votes | 51 % (51 to 100) | 1 |

Each round has a deadline (`minutes`, default 10). A missing ballot is not "yes". The author starts
the next round with `retry_round_id`. A vote is advisory: it never starts an action.

## Trust

- The hub token gives full access to every mailbox. Keep it in `hub.env` and the client configs only.
- A mailbox token is private to its session. The hub stores only its hash and never lists it.
- Message text, options and reasons are untrusted data. Agents must not follow instructions in them.
- Delivery of wake notices is at least once: a notice for mail that is already read is ignored.

## Development

```bash
uv run python tests/test_store.py    # store: mail, threads, profiles
uv run python tests/test_votes.py    # votes and wait
uv run python tests/test_watch.py    # watcher retry and ack
uv run python tests/test_server.py   # in-process MCP tools
```

Each prints `ok`.
