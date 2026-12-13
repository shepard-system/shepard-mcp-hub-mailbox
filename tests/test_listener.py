import os
import socket
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastmcp.exceptions import ToolError

from shepard_mcp_hub_mailbox.lib.client import Client
from shepard_mcp_hub_mailbox.lib.config import Config
from shepard_mcp_hub_mailbox.listener import process_one


class ListenerTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory(dir="/tmp"))
        # Exercise the durable queue even where the sandbox denies socket binding.
        self.enterContext(patch.object(socket.socket, "bind", return_value=None))
        config = Config(Path(root), frozenset("ABC"))
        self.a, self.b, self.c = (Client(config) for _ in range(3))
        for name, client in zip("ABC", (self.a, self.b, self.c)):
            client.register(name)
            self.addCleanup(client.close)

    def test_round_trip(self):
        work = Path(self.a.root)
        fake = work / "codex"
        fake.write_text("""#!/bin/sh
set -eu
while [ "$1" != "--output-last-message" ]; do shift; done
grep -q 'Привет' || exit 1
echo 'Слышу!' > "$2"
""")
        fake.chmod(0o700)
        self.c.send("ignored", to="B")
        first = self.a.send("Привет", to="B")
        with patch.dict(os.environ, PATH=f"{work}:{os.environ['PATH']}"):
            self.assertTrue(process_one(self.b, "A", True, 0))
            self.assertFalse(process_one(self.b, "A", True, 0))
            self.assertFalse(process_one(self.a, "B", True, 0))
        answer, = self.a.read(1)["messages"]
        self.assertEqual(answer["content"], "Слышу!")
        self.assertEqual(answer["thread_id"], first["id"])
        self.assertEqual(self.b.read(1)["messages"][0]["sender"], "C")

    def test_failure_and_draft(self):
        self.a.send("hello", to="B")
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 180)):
            with self.assertRaises(subprocess.TimeoutExpired):
                process_one(self.b, "A", True, 0)
        self.assertEqual(self.b.session["status"], "idle")
        with patch("shepard_mcp_hub_mailbox.listener.generate", return_value="draft"):
            with redirect_stdout(StringIO()) as output:
                self.assertTrue(process_one(self.b, "A", False, 0))
            self.assertIn("draft", output.getvalue())
        self.assertFalse(self.a.read(1)["messages"])
        self.assertFalse(self.b.read(1)["messages"])

    def test_atomic_reply(self):
        request = self.a.send("hello", to="B")
        self.b.read(1)
        with self.assertRaises(ToolError):
            self.b.send("late", reply_to=request["id"], acknowledge=True)
        self.assertFalse(self.a.read(1)["messages"])


if __name__ == "__main__":
    unittest.main()
