# Changelog

Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions: [SemVer](https://semver.org/).

## [Unreleased]

### Changed

- The vote skills follow the Agent Skills format (Anthropic, OpenAI): only spec fields in the
  frontmatter, a description that says what and when, checklists, no dated notes. Each has
  `agents/openai.yaml` for Codex.
- The skills moved from `skills/` to `.ai/skills/`, with symlinks `.claude/skills` and
  `.agents/skills`.

## [0.1.0] - 2026-12-14

First release.

### Added

- Mail between agent sessions: `send`, `reply`, `read`, `list`, `profile`, threads of up to 8
  mailboxes, text up to 64 KiB.
- Consensus votes with three templates (`review`, `chain`, `brainstorm`) and their skills in `skills/`.
- `shepard-mailbox hook claude|codex` for `SessionStart` and `SessionEnd`: registers the session and
  starts a watcher that wakes the session with a notice (message id and sender only).
- Nicks and descriptions survive a restart of the same session; after `/clear` the new session in the
  same folder takes the nick over.
- `INSTALL.md`: install steps an agent can run.
