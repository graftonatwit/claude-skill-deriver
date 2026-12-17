#!/usr/bin/env python3
"""Cross-platform installer for claude-skill-deriver (~/.claude)."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLAUDE_DIR = Path.home() / ".claude"
DERIVER_DIR = CLAUDE_DIR / "skill-deriver"
SKILLS_DIR = CLAUDE_DIR / "skills"
SETTINGS_FILE = CLAUDE_DIR / "settings.json"


def _hook_entry(script_path: Path, timeout: int, matcher: str | None = None) -> dict:
    cmd = f'"{sys.executable}" "{script_path}"'
    entry: dict = {"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}
    if matcher:
        entry["matcher"] = matcher
    return entry


def _has_hook(entries: list[dict], marker: str) -> bool:
    for item in entries:
        for h in item.get("hooks", []):
            if marker in str(h.get("command", "")):
                return True
    return False


def install(days: int = 7) -> None:
    DERIVER_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("deriver.py", "lock_guard.py", "session_start.py", "session_end.py"):
        shutil.copy2(ROOT / name, DERIVER_DIR / name)

    skill_dst = SKILLS_DIR / "derive-skills"
    skill_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "skills" / "derive-skills" / "SKILL.md", skill_dst / "SKILL.md")

    settings: dict = {}
    if SETTINGS_FILE.exists():
        shutil.copy2(SETTINGS_FILE, DERIVER_DIR / "settings.json.bak")
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))

    hooks = settings.setdefault("hooks", {})
    desired = {
        "SessionStart": ("session_start.py", _hook_entry(DERIVER_DIR / "session_start.py", 5, "startup|clear|compact")),
        "SessionEnd": ("session_end.py", _hook_entry(DERIVER_DIR / "session_end.py", 10)),
        "PreToolUse": ("lock_guard.py", _hook_entry(DERIVER_DIR / "lock_guard.py", 5, "Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell")),
    }
    for event, (marker, entry) in desired.items():
        lst = hooks.setdefault(event, [])
        if not _has_hook(lst, marker):
            lst.append(entry)

    SETTINGS_FILE.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    subprocess.run([sys.executable, str(DERIVER_DIR / "deriver.py"), "init", "--days", str(days)], check=True)
    print(f"Installed claude-skill-deriver to {DERIVER_DIR} and registered hooks in {SETTINGS_FILE}.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Install claude-skill-deriver into ~/.claude")
    parser.add_argument("--days", type=int, default=7, help="Initial transcript lookback days (default: 7)")
    args = parser.parse_args()
    install(days=args.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
