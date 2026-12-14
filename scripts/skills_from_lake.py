"""Write the vote skills from the knowledge lake into skills/, without lake metadata.

Usage: uv run python scripts/skills_from_lake.py <folder with SKILL-mailbox-*.md>

The frontmatter keeps only `name` and `description`. Links to the other vote skills become their
names, the `**Up:**` line goes. Any other lake link stops the script: it must not be published."""

import re
import sys
from pathlib import Path

for src in sorted(Path(sys.argv[1]).glob("SKILL-mailbox-*.md")):
    _, meta, body = src.read_text().split("---\n", 2)
    keep = dict(line.split(":", 1) for line in meta.splitlines() if line.startswith(("name:", "description:")))
    body = re.sub(r"\[\[SKILL-(mailbox-[a-z]+)\]\]", r"`\1`", body)
    body = re.sub(r"\n\*\*Up:\*\*.*", "", body).rstrip() + "\n"
    if "[[" in body:
        sys.exit(f"{src.name}: a lake link is left")
    out = Path("skills", keep["name"].strip(), "SKILL.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"---\nname:{keep['name']}\ndescription:{keep['description']}\n---\n{body}")
    print(out)
