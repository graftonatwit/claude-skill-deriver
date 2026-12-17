#!/usr/bin/env python3
"""PreToolUse hook enforcing the curator lock on hand-written and approved skills."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLAUDE_DIR = Path.home() / ".claude"
SKILLS_DIR = CLAUDE_DIR / "skills"
AGENTS_SKILLS_DIR = Path.home() / ".agents" / "skills"
DERIVER_DIR = CLAUDE_DIR / "skill-deriver"
LOCK_FILE = DERIVER_DIR / "curator-lock.json"

PROTECTED_DERIVER_FILES = {
    "curator-lock.json",
    "lock_guard.py",
    "deriver.py",
    "session_start.py",
    "session_end.py",
}

READ_ONLY_CMD_PREFIXES = (
    "cat ",
    "head ",
    "tail ",
    "less ",
    "ls ",
    "dir ",
    "rg ",
    "grep ",
    "find ",
    "get-content ",
    "get-childitem ",
    "select-string ",
    "type ",
)

SAFE_DERIVER_SUBCMDS = ("status", "scan", "verify-locks", "approve", "reject")


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(p))))


def _is_unlocked_now(meta: dict[str, Any], now_ts: float | None = None) -> bool:
    if not meta.get("locked", False):
        return True
    until = meta.get("unlocked_until")
    if not until:
        return False
    try:
        dt = datetime.fromisoformat(until)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cur = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
        return cur < dt.timestamp()
    except ValueError:
        return False


def load_locked_skills(lock_file: Path = LOCK_FILE) -> set[str]:
    if not lock_file.exists():
        return set()
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return set()
    locked: set[str] = set()
    for name, meta in data.get("skills", {}).items():
        if isinstance(meta, dict) and not _is_unlocked_now(meta):
            locked.add(name)
    return locked


def check_file_target(
    file_path: str,
    locked_skills: set[str],
    skills_dir: Path = SKILLS_DIR,
    agents_skills_dir: Path = AGENTS_SKILLS_DIR,
    deriver_dir: Path = DERIVER_DIR,
) -> str | None:
    if not file_path:
        return None
    norm_target = _norm(file_path)

    for fname in PROTECTED_DERIVER_FILES:
        if norm_target == _norm(deriver_dir / fname):
            return f"Curator lock protects `{fname}` from agent modification."

    for base_dir in (skills_dir, agents_skills_dir):
        norm_base = _norm(base_dir)
        prefix = norm_base + os.sep
        if norm_target.startswith(prefix):
            rel = norm_target[len(prefix) :]
            skill_name = rel.split(os.sep, 1)[0]
            if skill_name in locked_skills:
                return (
                    f"Skill `{skill_name}` is curator-locked and cannot be mutated directly. "
                    f"To edit it intentionally, the user can run: "
                    f"`! python ~/.claude/skill-deriver/deriver.py unlock {skill_name}`"
                )
    return None


def check_shell_command(command: str, locked_skills: set[str]) -> str | None:
    if not command:
        return None
    low = command.strip().lower()

    # Never allow the agent to unlock or tamper with curator-lock.json via shell
    if "deriver.py" in low and re.search(r"\bderiver\.py\s+unlock\b", low):
        return "Curator lock forbids the agent from unlocking skills. Ask the user to run `! python ~/.claude/skill-deriver/deriver.py unlock <skill>`."

    for fname in PROTECTED_DERIVER_FILES:
        if fname in low:
            # Allow safe read-only / explicit CLI subcommands on deriver.py
            if fname == "deriver.py" and any(re.search(rf"\bderiver\.py\s+{sub}\b", low) for sub in SAFE_DERIVER_SUBCMDS):
                continue
            if any(low.startswith(p) for p in READ_ONLY_CMD_PREFIXES) and not any(op in low for op in (">", ">>", "tee ", "rm ", "del ", "mv ", "set-content", "out-file")):
                continue
            return f"Curator lock protects `{fname}` from shell modification."

    if "skills" in low and (".claude" in low or ".agents" in low):
        # Allow pure read-only inspection
        is_read_only = any(low.startswith(p) for p in READ_ONLY_CMD_PREFIXES) and not any(
            op in low for op in (">", ">>", "tee ", "rm ", "del ", "mv ", "cp ", "copy ", "move ", "set-content", "out-file", "remove-item")
        )
        if not is_read_only:
            for skill in locked_skills:
                if skill.lower() in low:
                    return (
                        f"Curator lock blocked shell mutation targeting locked skill `{skill}`. "
                        f"User can unlock via `! python ~/.claude/skill-deriver/deriver.py unlock {skill}`."
                    )
    return None


def evaluate_pretooluse(
    payload: dict[str, Any],
    skills_dir: Path = SKILLS_DIR,
    agents_skills_dir: Path = AGENTS_SKILLS_DIR,
    deriver_dir: Path = DERIVER_DIR,
    lock_file: Path = LOCK_FILE,
) -> dict[str, Any]:
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return {}

    locked_skills = load_locked_skills(lock_file)
    reason: str | None = None

    if tool_name in {"Edit", "Write", "MultiEdit", "NotebookEdit"}:
        target = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        reason = check_file_target(target, locked_skills, skills_dir, agents_skills_dir, deriver_dir)
    elif tool_name in {"Bash", "PowerShell"}:
        cmd = str(tool_input.get("command") or "")
        reason = check_shell_command(cmd, locked_skills)

    if reason:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
            "systemMessage": reason,
        }
    return {}


def main() -> int:
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw.strip() else {}
        result = evaluate_pretooluse(payload)
        if result:
            print(json.dumps(result))
    except Exception:
        # Never crash unrelated tool calls
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
