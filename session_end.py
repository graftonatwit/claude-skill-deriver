#!/usr/bin/env python3
"""Incremental SessionEnd hook: pre-filters only the ended session's transcript at 0 LLM tokens."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from deriver import scan_transcripts  # noqa: E402


def main() -> int:
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        data = json.loads(raw) if raw.strip() else {}
        tpath = data.get("transcript_path")
        if tpath:
            scan_transcripts(single_file=Path(tpath))
    except Exception:
        # Never block or fail session shutdown
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
