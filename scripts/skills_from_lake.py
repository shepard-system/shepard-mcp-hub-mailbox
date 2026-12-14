"""Write the vote skills from the knowledge lake into .ai/skills/, without lake metadata.

Usage: uv run python scripts/skills_from_lake.py <folder with SKILL-mailbox-*.md>

The frontmatter keeps only the Agent Skills fields below. Links to the other vote skills become their
names, the `**Up:**` line goes. Any other lake link stops the script: it must not be published.
`agents/openai.yaml` (Codex UI metadata) lives only in this repo; the script does not touch it."""

import re
import sys
from pathlib import Path

KEYS = ("name", "description", "license", "compatibility")

for src in sorted(Path(sys.argv[1]).glob("SKILL-mailbox-*.md")):
    _, meta, body = src.read_text().split("---\n", 2)
    fields = dict(line.split(":", 1) for line in meta.splitlines() if line.split(":", 1)[0] in KEYS)
    body = re.sub(r"\[\[SKILL-(mailbox-[a-z]+)\]\]", r"`\1`", body)
    body = re.sub(r"\n\*\*Up:\*\*.*", "", body)
    body = re.sub(r"(\s*\n---)*\s*\Z", "\n", body, count=1)  # no rule or blank line at the end
    if "[[" in body:
        sys.exit(f"{src.name}: a lake link is left")
    out = Path(".ai/skills", fields["name"].strip(), "SKILL.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("---\n" + "".join(f"{k}:{fields[k]}\n" for k in KEYS if k in fields) + "---\n" + body)
    print(out)
