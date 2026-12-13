"""Bridge to live Claude Code sessions: write a message into a session's own inbox socket.

Reverse-engineered from Claude Code 2.1.346 (not a public API, may break on update):
registry `~/.claude/sessions/<pid>.json`, peer token in `<pid>.<sha256(socket)>.key`,
one connection = an auth line plus one `user` frame, no reply. Opt-in: MAILBOX_CLAUDE=1.
"""

import hashlib
import json
import os
import socket
from pathlib import Path
from uuid import uuid4

from fastmcp.exceptions import ToolError

from . import runtime
from .lib.config import Config
from .server import mcp
from .tools import Name, Text, Token

SESSIONS = Path("~/.claude/sessions").expanduser()
TAG = "cross-session-message"


def sessions() -> dict[str, list[dict]]:
    """Live Claude sessions whose name is a permitted mailbox name."""
    config, found = Config.from_env(), {}
    for path in SESSIONS.glob("*.json"):
        try:
            info = json.loads(path.read_text())
            os.kill(info["pid"], 0)
            found.setdefault(config.check(info["name"]), []).append(info)
        except (OSError, ValueError, KeyError, TypeError, ToolError):
            continue
    return found


def deliver(session: dict, sender: str, content: str) -> str:
    sock = session["messagingSocketPath"]
    key = SESSIONS / f"{session['pid']}.{hashlib.sha256(sock.encode()).hexdigest()}.key"
    token = json.loads(key.read_text())["peerToken"]
    # No `from` attribute: Claude must not answer with SendMessage, it cannot reach us.
    body = (
        f'<{TAG} from-name="mailbox:{sender}" from-mode="prompting">\n'
        f"{content.replace(f'</{TAG}', f'&lt;/{TAG}')}\n\n"
        f'(Shepard mailbox. To reply, call mailbox_send to "{sender}"; '
        "without that tool, tell your user.)\n"
        f"</{TAG}>"
    )
    msg_id = str(uuid4())
    frames = [
        {"type": "auth", "token": token},
        {"msgV": 1, "msg_id": msg_id, "type": "user",
         "message": {"role": "user", "content": body}, "priority": "next"},
    ]
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(sock)
        s.sendall(b"".join(json.dumps(f).encode() + b"\n" for f in frames))
    return msg_id


def claude_sessions() -> dict:
    """List live Claude Code sessions that can receive mail."""
    return {"sessions": [
        {"name": name, "status": s.get("status"), "cwd": s.get("cwd")}
        for name, found in sorted(sessions().items()) for s in found
    ]}


def claude_send(token: Token, to: Name, content: Text) -> dict:
    """Wake a live Claude Code session with a message. No read receipt: the reply, if any, comes by mailbox."""
    sender = runtime.client(token).identity()
    if not content.strip() or len(content.encode()) > 65536:
        raise ToolError("Expected nonblank text up to 64 KiB")
    found = sessions().get(to, [])
    if len(found) != 1:
        raise ToolError(f"Expected one live Claude session named {to!r}, found {len(found)}")
    try:
        return {"msg_id": deliver(found[0], sender, content), "to": to, "delivered": True}
    except (OSError, ValueError, KeyError) as e:
        raise ToolError(f"Claude session {to!r} did not take the message ({type(e).__name__})") from None


if os.getenv("MAILBOX_CLAUDE") == "1":
    mcp.tool(claude_sessions, annotations={"readOnlyHint": True})
    mcp.tool(claude_send)
