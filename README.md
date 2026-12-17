# claude-skill-deriver

Lightweight, Hermes-inspired **self-deriving skills** for **Claude Code** — with a **0-token Python pre-filter**, **human review gate**, and **SHA-256 curator lock** so the agent never silently mutates your hand-written skills.

![Architecture](assets/architecture.jpg)

## Why

- **Zero background daemons:** No polling loop or resident service (0% idle CPU/RAM). Everything runs via short-lived Claude Code lifecycle hooks (`SessionEnd`, `SessionStart`, `PreToolUse`).
- **Minimal tokens:** A stdlib-only Python pre-filter scans newly appended `.jsonl` bytes on session exit, skips bloated attachment/snapshot lines before JSON parsing, scrubs secrets/paths, and queues only tiny compact digests. Claude never reads raw transcripts.
- **Human review gate:** Candidates are drafted lazily on `/derive-skills` into `~/.claude/skill-deriver/pending/<name>/SKILL.md`—never directly into `~/.claude/skills/`.
- **Curator lock:** All existing hand-written skills and newly approved skills are hashed into `curator-lock.json`. A `PreToolUse` hook denies `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, and shell mutations targeting locked skills or the lock files themselves.

## Install

Requires Python 3.10+ and Claude Code (no third-party Python packages).

```bash
git clone https://github.com/graftonatwit/claude-skill-deriver.git
cd claude-skill-deriver
python install.py
```

What `install.py` does:
1. Copies `deriver.py`, `lock_guard.py`, `session_start.py`, and `session_end.py` to `~/.claude/skill-deriver/`.
2. Installs the `/derive-skills` skill to `~/.claude/skills/derive-skills/SKILL.md`.
3. Backs up `~/.claude/settings.json` to `~/.claude/skill-deriver/settings.json.bak` and registers `SessionStart`, `SessionEnd`, and `PreToolUse` hooks using your exact `python` executable.
4. Runs `deriver.py init --days 7` to lock existing skills and baseline older history.

## Usage

- **Automatic detection:** When a session ends, `session_end.py` incrementally scans that session's transcript at 0 LLM tokens. On your next session start, `session_start.py` surfaces a 1-line notice if candidates are queued.
- **Review & approve:** Run `/derive-skills` in Claude Code to draft a candidate from its compact digest and choose **Approve & lock**, **Edit draft**, or **Reject**.
- **Manual CLI:**
  ```bash
  python ~/.claude/skill-deriver/deriver.py status
  python ~/.claude/skill-deriver/deriver.py scan --days 7
  python ~/.claude/skill-deriver/deriver.py verify-locks
  ```
- **Editing a locked skill:** `PreToolUse` blocks Claude from unlocking skills itself. Unlock from your own prompt/terminal, edit, then re-lock:
  ```bash
  python ~/.claude/skill-deriver/deriver.py unlock <skill-name>
  python ~/.claude/skill-deriver/deriver.py lock <skill-name>
  ```

## Tests

```bash
python -m unittest discover -s tests -v
```
