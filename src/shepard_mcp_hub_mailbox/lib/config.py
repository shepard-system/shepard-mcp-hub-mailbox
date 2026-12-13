import os
import re
from dataclasses import dataclass
from pathlib import Path

from fastmcp.exceptions import ToolError

MAX_LIMIT = 100


@dataclass(frozen=True)
class Config:
    root: Path
    allowed: frozenset[str]

    @classmethod
    def from_env(cls):
        root = Path(os.getenv("MAILBOX_DIR") or "~/.shepard/mailbox").expanduser()
        names = os.getenv("MAILBOX_ALLOW", "*")
        return cls(root.absolute(), frozenset(n.strip() for n in names.split(",")))

    def check(self, name):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name) or (
            "*" not in self.allowed and name not in self.allowed
        ):
            raise ToolError("Invalid or disallowed mailbox name")
        return name
