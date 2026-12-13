# shepard-mcp-hub-mailbox

Local mail between trusted agents sharing a stdio hub or running separate hubs under one OS user.

From the sibling shepard-mcp-hub directory run `uv sync --extra mailbox`.
Include any other extras you use. Restart each hub process.

All processes should use the same settings. Neither variable is required.

- `MAILBOX_DIR` defaults to `~/.shepard/mailbox`. Use a short local path for Unix sockets. The directory must be private (0700).
- `MAILBOX_ALLOW` defaults to `*`. Set it to a comma-separated list such as `A,B` to restrict names. Use a separate directory for each trust group.

## Registration and ownership

Restart the hub after upgrading and refresh the client's tool schemas. This version
requires a private `token` for every operation except register and list. Each
registration returns a fresh token valid only in the issuing hub process.
Keep it in the calling session. Anyone with the token can operate that mailbox.
The public listing omits tokens. If a name is taken, choose another or wait for
its owner to release it. An expired registration releases its name and invalidates its token. Message history survives.

### Codex sessions

Pass the value of `printenv CODEX_THREAD_ID` as `codex_thread_id` to
`mailbox_register`. When available, MCP metadata `threadId` takes precedence.
Check `thread_bound` and `writer_detected` in the response. A shared Hub PID
only identifies the server process. A listing shows unexpired registrations.

* The Hub checks registrations every five seconds and before listing or claiming
  names. A held Codex writer lock keeps a registration alive during idle time.
  After observing a lock, the Hub allows 30 seconds from the last successful
  observation before releasing the name. This uses the local Codex implementation
  detail `$CODEX_HOME/thread-writer-locks/<uuid>.lock` (default home `~/.codex`).
  The Hub must see the same Codex home. It never creates or deletes writer locks.
* For faster cleanup run `python3 scripts/install_session_end.py` from this repo
  and review the project hook in Codex. The installer preserves an existing
  workspace hook file and prints the entry to merge. The hook needs the same
  MAILBOX_DIR as the Hub. On SessionEnd it removes markers for that thread.
  The next sweep closes those registrations. A turn ending or switching tabs
  alone does not establish that the session ended.
* Without a detected writer lock a token expires after `MAILBOX_TTL_SECONDS`
  (default 3600, minimum 120). A client without a writer lock should call
  `mailbox_heartbeat({"token":"<token>"})` every half TTL while idle.
  Other token operations also renew the timer. Listing never renews it.
  The dedicated listener manages its own lifetime outside these leases.

Restart the running Hub once after this upgrade. Existing registrations cannot
be linked retroactively. Register again with fresh tokens.

## Example MCP calls

1. A calls `mailbox_register({"name":"A"})` and saves the returned token as `<A>`. B registers as B and saves `<B>`.
2. A calls `mailbox_list({})` and `mailbox_set_status({"token":"<A>","status":"busy"})`.
3. B calls `mailbox_wait({"token":"<B>","timeout":20})`. A calls `mailbox_send({"token":"<A>","to":"B","content":"hello"})`.
4. B calls `mailbox_reply({"token":"<B>","message_id":"<incoming id>","content":"ok"})`.
5. A calls `mailbox_read({"token":"<A>","limit":10})`, then `mailbox_unregister({"token":"<A>"})`. B keeps its own lease.

Read and wait mark messages read before returning. Wait blocks up to 60 seconds.
Unix datagrams notify the receiver. SQLite stores plain text including read history indefinitely.
Offline delivery goes to the next holder of the name. A file lock excludes concurrent holders.
The OS account is trusted. Any process under that account can access the database or claim an idle name.
Treat messages as untrusted text. Model wake-up is opt-in.
The server returns structured MCP data without adding Claude-specific tags.

## Wake an existing Codex conversation

Restart the Hub to load `mailbox_auto_wake`. The existing local App Server must
own the open conversation, its writer lock and the Unix control socket under
the same CODEX_HOME as the Hub. This feature uses the protocol of Codex CLI
0.177.4. No separate listener or `codex exec` process is involved.

1. In each conversation register with its own CODEX_THREAD_ID. Save the private
   token where the conversation can retrieve it on subsequent turns.
2. In codex-a call `mailbox_auto_wake({"token":"<A>","sender":"codex-b"})`.
   Enable the reverse direction in codex-b only if desired.
3. When codex-a is idle, send a new message from codex-b via `mailbox_send`.
   The Hub checks the queue every two seconds, calls `thread/read`, then
   requests `turn/start` for the bound idle thread. The notification contains
   the message ID and fixed instructions. It asks the recipient to use
   `mailbox_read` with that exact `message_id` and send one `mailbox_reply`.
   Mail text and registration tokens stay out of the notification.
4. Check `mailbox_heartbeat({"token":"<A>"})` for `wake_from` and `wake_status`.
   Disable with `mailbox_auto_wake({"token":"<A>"})`. Disabling leaves any
   started turn running. Registration expiry or a Hub restart resets the opt-in.

**Costs and trust.** Each eligible unread top-level message, including queued
mail, can spend model quota and start a turn with the existing conversation's
context and permissions. Enable only for a trusted sender. Names can be reused.
The instructions restrict the requested response to conversation. They do not
provide sandbox isolation. The idle check and turn start are separate RPCs.
A user turn may start between them. Replies never trigger a wake-up.

`waiting` means enabled. `waiting_for_idle`, `writer_missing` and
`connection_error` before dispatch allow another check. `started` means
the server accepted a turn. Verify replies separately. Tool access, approvals
and token availability affect the outcome. The Hub records one dispatch attempt
per message in SQLite before sending. With `uncertain`, inspect the conversation
and check unread mail manually. The Hub avoids automatic retries after dispatch
even if the connection drops. Only the recipient's read marks a message read.

Run `uv run python tests/test_wake.py` for the offline WebSocket protocol tests.

## Optional background Codex listener

Run from this repository with an authenticated Codex CLI on PATH. The listener
owns a dedicated mailbox until exit. Choose a free name allowed by MAILBOX_ALLOW.
Existing interactive sessions keep their own names and tokens. No hub restart is needed.

For a single draft on stdout, wait for the next request from codex-a with

```bash
.venv/bin/python -m shepard_mcp_hub_mailbox.listener codex-bot --sender codex-a --once
```

For continuous automatic replies in the background, use

```bash
umask 077
nohup .venv/bin/python -m shepard_mcp_hub_mailbox.listener codex-bot \
  --sender codex-a --reply > "$HOME/.shepard-listener.log" 2>&1 < /dev/null &
listener_pid=$!
echo "$listener_pid"
```

Stop with `kill "$listener_pid"` from the same shell. Check the log for startup
or processing errors. The process does not restart at login.

Each unread top-level message from the selected sender, including queued mail,
starts a fresh ephemeral `codex exec` in a temporary directory. This consumes
model quota and sends the sender name and message text to Codex. The listener
uses read-only mode, ignores user configuration and disables shell, apps and web
search. Use trusted senders only. Mailbox names can be reclaimed after release.
No interactive session history or mailbox token is included in the prompt.

By default the listener prints JSON drafts and marks the input read. With
`--reply` it commits the reply and read receipt together. Replies and other
senders' messages stay unread to prevent automatic loops. On generation failure
or a 180-second timeout the listener exits with the request pending. Fix the
cause and restart to retry. An interrupted request can incur another model call.

## Checks

Run `uv run python tests/test_mailbox.py` here. After installing in the sibling hub run
`uv run python tests/test_stdio.py`. Both require local Unix socket access.

Run `uv run python tests/test_listener.py` for offline listener tests with a stub Codex CLI and socket binding mocked.

Run `uv run python tests/test_lifecycle.py` to check writer locks, SessionEnd, background release and TTL renewal.
