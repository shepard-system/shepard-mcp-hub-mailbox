# Install the Shepard mailbox

Instructions for an AI coding agent (Claude Code, Codex). The user gives you this file and asks you to
install the mailbox. Do the steps in order and run each check.

Rules:

- Never print the hub token or a mailbox token. Read them from files in commands; do not echo them.
- Before you change a file outside the clone folder, make a backup copy (`<file>.bak-shepard`).
- Keep every hook, MCP server and setting that the user already has. Add; do not replace.
- If a check fails, stop and show the user the command and its output.

## 0. Ask and check

Ask the user:

1. Which clients: Claude Code, Codex or both.
2. The folder for the clones. Default: `~/.shepard/src`. Below it is `DIR`.

Check that these commands work: `git --version`, `uv --version`, `docker info`, `openssl version`.
Python 3.14 comes through uv.

## 1. Get the code

The hub finds the mailbox through `../shepard-mcp-hub-mailbox`, so clone both into the same folder:

```bash
mkdir -p DIR && cd DIR
git clone https://github.com/shepard-system/shepard-mcp-hub.git
git clone https://github.com/shepard-system/shepard-mcp-hub-mailbox.git
```

## 2. Make the hub token

If `~/.shepard/hub.env` exists, keep it. If not:

```bash
mkdir -p ~/.shepard && (umask 077 && printf 'SHEPARD_HUB_TOKEN=%s\nSHEPARD_HUB_URL=http://127.0.0.1:8700/mcp\n' \
  "$(openssl rand -hex 32)" > ~/.shepard/hub.env)
```

Check: `ls -l ~/.shepard/hub.env` shows `-rw-------`.

## 3. Run the hub

```bash
cd DIR/shepard-mcp-hub
docker build -q --build-context mailbox=../shepard-mcp-hub-mailbox -t shepard-mcp-hub .
docker run -d --name shepard-mcp-hub --restart unless-stopped -p 127.0.0.1:8700:8000 \
  -v shepard-mailbox:/data --env-file ~/.shepard/hub.env shepard-mcp-hub
```

Check: `curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8700/mcp` prints `401`
(the hub runs and refuses calls without the token).

## 4. Install the hook command

```bash
cd DIR/shepard-mcp-hub-mailbox && uv sync --no-dev
```

`HOOK` below is the absolute path of `DIR/shepard-mcp-hub-mailbox/.venv/bin/shepard-mailbox`.
Check: `HOOK` exists and is executable.

## 5. Claude Code

Add the hub for all projects:

```bash
set -a; . ~/.shepard/hub.env; set +a
claude mcp add --scope user --transport http shepard-mcp-hub "$SHEPARD_HUB_URL" \
  --header "Authorization: Bearer $SHEPARD_HUB_TOKEN"
```

In `~/.claude/settings.json`, add one entry to `hooks.SessionStart` and one to `hooks.SessionEnd`:

```json
{ "hooks": [ { "type": "command", "command": "HOOK hook claude", "timeout": 30 } ] }
```

Copy the vote skills:

```bash
mkdir -p ~/.claude/skills && cp -R DIR/shepard-mcp-hub-mailbox/.ai/skills/mailbox-* ~/.claude/skills/
```

## 6. Codex

Add this to `~/.codex/config.toml`. Write the token with a command that reads `~/.shepard/hub.env`.

```toml
# Top level. Codex unloads a thread at once after /clear, so the old thread gets no wake.
thread_unload_delay_secs = 0

[mcp_servers.shepard-mcp-hub]
url = "http://127.0.0.1:8700/mcp"
http_headers = { Authorization = "Bearer <SHEPARD_HUB_TOKEN>" }

# Without these, Codex asks the user before each mailbox call.
[mcp_servers.shepard-mcp-hub.tools]
mailbox_list = { approval_mode = "approve" }
mailbox_read = { approval_mode = "approve" }
mailbox_send = { approval_mode = "approve" }
mailbox_reply = { approval_mode = "approve" }
mailbox_profile = { approval_mode = "approve" }
mailbox_wait = { approval_mode = "approve" }
mailbox_vote = { approval_mode = "approve" }
mailbox_vote_status = { approval_mode = "approve" }
```

In `~/.codex/hooks.json`, add the same `SessionStart` and `SessionEnd` entries as for Claude Code,
with the command `HOOK hook codex`.

Copy the vote skills:

```bash
mkdir -p ~/.codex/skills && cp -R DIR/shepard-mcp-hub-mailbox/.ai/skills/mailbox-* ~/.codex/skills/
```

## 7. Check

Tell the user to start a new session in each client. In Claude Code the context shows
`Shepard mailbox: you are "<name>"`; Codex registers at the first prompt. Then:

1. `mailbox_list` shows each live session.
2. Session A sends a message to session B with `mailbox_send`.
3. Session B wakes with a notice and reads the message with `mailbox_read`.

## Update

```bash
cd DIR/shepard-mcp-hub-mailbox && git pull && uv sync --no-dev
cd DIR/shepard-mcp-hub && git pull
docker build -q --build-context mailbox=../shepard-mcp-hub-mailbox -t shepard-mcp-hub .
docker rm -f shepard-mcp-hub
```

Then run the `docker run` command of step 3 again and copy the skills again (steps 5 and 6).
The mail stays in the `shepard-mailbox` volume.

## Remove

Remove the hooks, the `shepard-mcp-hub` MCP entries and the `mailbox-*` skills from the client
configs, then `docker rm -f shepard-mcp-hub`. To delete the mail too: `docker volume rm shepard-mailbox`.
