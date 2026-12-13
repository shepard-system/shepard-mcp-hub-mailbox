"""Install the mailbox SessionEnd command for this workspace."""
import json
import shlex
import sys
from pathlib import Path


def install(path, python):
    command = shlex.join([str(python), "-m", "shepard_mcp_hub_mailbox.lifecycle"])
    config = {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": command}]}]}}
    path.parent.mkdir(exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            json.dump(config, file, indent=2)
            file.write("\n")
    except FileExistsError:
        sys.exit(f"Preserved {path}. Check or merge this entry manually.\n{json.dumps(config, indent=2)}")
    print(f"Installed {path}")


if __name__ == "__main__":
    repo = Path(__file__).resolve().parents[1]
    python = repo / ".venv/bin/python"
    if not python.is_file():
        sys.exit("Run uv sync in the mailbox repository first.")
    install(repo.parent / ".codex/hooks.json", python)
