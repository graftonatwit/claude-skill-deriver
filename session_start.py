#!/usr/bin/env python3
"""Ultra-fast SessionStart hook: reads only queue.json and pending/ (0 transcript scanning)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

DERIVER_DIR = Path.home() / ".claude" / "skill-deriver"
QUEUE_FILE = DERIVER_DIR / "queue.json"
PENDING_DIR = DERIVER_DIR / "pending"


def build_startup_payload(deriver_dir: Path = DERIVER_DIR) -> dict | None:
    queue_file = deriver_dir / "queue.json"
    pending_dir = deriver_dir / "pending"

    candidates = []
    if queue_file.exists():
        try:
            data = json.loads(queue_file.read_text(encoding="utf-8"))
            candidates = data.get("candidates", [])
        except (json.JSONDecodeError, OSError):
            candidates = []

    staged = []
    if pending_dir.exists():
        staged = sorted(p.name for p in pending_dir.iterdir() if p.is_dir() and (p / "SKILL.md").exists())

    if not candidates and not staged:
        return None

    names = [c.get("suggested_name", c.get("id", "workflow")) for c in candidates[:3]]
    parts = []
    if candidates:
        parts.append(f"{len(candidates)} derived skill candidate(s) queued ({', '.join(names)})")
    if staged:
        parts.append(f"{len(staged)} drafted skill(s) awaiting approval ({', '.join(staged[:3])})")

    notice = (
        "[skill-deriver] "
        + "; ".join(parts)
        + ". Let the user know in one brief line that skill candidate(s) are ready for review via `/derive-skills`."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": notice,
        }
    }


def main() -> int:
    payload = build_startup_payload()
    if payload:
        print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
