#!/usr/bin/env python3
"""Zero-token incremental chat-history pre-filter, staging queue, and curator lock."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLAUDE_DIR = Path.home() / ".claude"
SKILLS_DIR = CLAUDE_DIR / "skills"
PROJECTS_DIR = CLAUDE_DIR / "projects"
DERIVER_DIR = CLAUDE_DIR / "skill-deriver"
PENDING_DIR = DERIVER_DIR / "pending"
LOCK_FILE = DERIVER_DIR / "curator-lock.json"
QUEUE_FILE = DERIVER_DIR / "queue.json"
STATE_FILE = DERIVER_DIR / "state.json"
REJECTED_FILE = DERIVER_DIR / "rejected.json"
CONFIG_FILE = DERIVER_DIR / "config.json"

SKIP_SKILL_DIRS = {"synced", ".trash", ".git"}

DEFAULT_CONFIG: dict[str, Any] = {
    "max_queue": 5,
    "min_score": 4,
    "initial_lookback_days": 7,
    "max_digest_chars": 1200,
    "excluded_path_markers": [
        "02-personal",
        "03-professional",
        ".ssh",
        ".gnupg",
        "credentials",
        "appdata\\local\\temp",
        "appdata/local/temp",
    ],
}

CORRECTION_RE = re.compile(
    r"\b(always|never|instead of|don't use|do not use|make sure to|stop using|remember to|from now on)\b",
    re.IGNORECASE,
)

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"https://[a-zA-Z0-9\-]+\.vault\.azure\.net/secrets/[^\s\"']+"), "[REDACTED_KEYVAULT_URI]"),
    (re.compile(r"(?i)(password|secret|api_key|apikey|token|connection_string)\s*[:=]\s*['\"]?[^\s'\";,]{6,}"), r"\1=[REDACTED]"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
]

# Fast byte-level precheck to skip bloated attachment/snapshot lines without json.loads
PARSEABLE_LINE_MARKERS = ('"type":"user"', '"type": "user"', '"type":"assistant"', '"type": "assistant"')
SKIP_LINE_MARKERS = ('"type":"attachment"', '"type":"api-request-shape"', '"type":"file-history-snapshot"')


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def get_config(deriver_dir: Path = DERIVER_DIR) -> dict[str, Any]:
    cfg_path = deriver_dir / "config.json"
    cfg = dict(DEFAULT_CONFIG)
    loaded = load_json(cfg_path, {})
    if isinstance(loaded, dict):
        cfg.update(loaded)
    return cfg


def scrub_text(text: str, max_len: int | None = None) -> str:
    if not text:
        return ""
    out = text
    home_str = str(Path.home())
    if home_str:
        out = out.replace(home_str, "~").replace(home_str.replace("\\", "/"), "~")
    for pattern, repl in SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    out = re.sub(r"\s+", " ", out).strip()
    if max_len and len(out) > max_len:
        return out[: max_len - 3] + "..."
    return out


def is_excluded_cwd(cwd: str, excluded_markers: list[str]) -> bool:
    if not cwd:
        return False
    norm = cwd.replace("/", "\\").lower()
    return any(m.replace("/", "\\").lower() in norm for m in excluded_markers)


def hash_skill_dir(skill_dir: Path) -> str:
    h = hashlib.sha256()
    if not skill_dir.exists():
        return ""
    for p in sorted(skill_dir.rglob("*")):
        if p.is_file() and ".git" not in p.parts:
            rel = p.relative_to(skill_dir).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def ensure_dirs(deriver_dir: Path = DERIVER_DIR) -> None:
    deriver_dir.mkdir(parents=True, exist_ok=True)
    (deriver_dir / "pending").mkdir(parents=True, exist_ok=True)


def list_installed_skills(skills_dir: Path = SKILLS_DIR) -> dict[str, Path]:
    if not skills_dir.exists():
        return {}
    out: dict[str, Path] = {}
    for entry in sorted(skills_dir.iterdir()):
        if entry.is_dir() and entry.name not in SKIP_SKILL_DIRS:
            out[entry.name] = entry
    return out


def load_skill_keywords(skills_dir: Path = SKILLS_DIR) -> set[str]:
    keywords: set[str] = set()
    for name in list_installed_skills(skills_dir):
        for part in re.split(r"[-_]+", name.lower()):
            if len(part) >= 3:
                keywords.add(part)
    return keywords


def sync_curator_locks(
    skills_dir: Path = SKILLS_DIR,
    lock_file: Path = LOCK_FILE,
    default_source: str = "hand-written",
) -> dict[str, Any]:
    data = load_json(lock_file, {"version": 1, "skills": {}})
    skills_map: dict[str, Any] = data.setdefault("skills", {})
    installed = list_installed_skills(skills_dir)
    added = 0
    for name, path in installed.items():
        if name not in skills_map:
            skills_map[name] = {
                "locked": True,
                "source": default_source,
                "sha256": hash_skill_dir(path),
                "locked_at": utc_now_iso(),
                "unlocked_until": None,
            }
            added += 1
    save_json(lock_file, data)
    return {"total": len(skills_map), "added": added, "data": data}


def slugify(text: str, fallback: str = "derived-workflow") -> str:
    cleaned = re.sub(r"https?://\S+", " ", text)
    cleaned = re.sub(r'@?"[^"]+"', " ", cleaned)
    words = re.findall(r"[a-z][a-z0-9]{1,}", cleaned.lower())
    stop = {
        "the", "and", "for", "with", "this", "that", "how", "can", "you", "please",
        "want", "really", "could", "would", "make", "sure", "create", "like", "just",
        "also", "into", "from", "have", "need", "some", "work", "here", "over", "then",
    }
    filtered = [w for w in words if w not in stop and len(w) > 2][:4]
    slug = "-".join(filtered) if filtered else fallback
    return slug[:40].strip("-") or fallback


def _is_noise_user_text(text: str) -> bool:
    return text.startswith(
        (
            "<",
            "Base directory for this skill:",
            "[Request interrupted",
            "[Image:",
            "This session is being continued",
            "## ",
        )
    )


def extract_session_signals(
    jsonl_path: Path,
    offset: int,
    cfg: dict[str, Any],
) -> tuple[int, dict[str, Any] | None]:
    """Read newly appended JSONL bytes from `offset` and extract compact workflow signals."""
    size = jsonl_path.stat().st_size
    if offset > size:
        offset = 0
    if offset == size:
        return size, None

    user_prompts: list[str] = []
    tool_seq: list[str] = []
    tool_targets: list[str] = []
    error_count = 0
    recovery_loops = 0
    had_recent_error = False
    corrections: list[str] = []
    cwd = ""
    session_id = jsonl_path.stem

    with jsonl_path.open("rb") as f:
        f.seek(offset)
        raw_bytes = f.read()
        new_offset = f.tell()

    for raw_line in raw_bytes.splitlines():
        if not raw_line:
            continue
        try:
            line = raw_line.decode("utf-8", errors="ignore")
        except Exception:
            continue

        if any(m in line for m in SKIP_LINE_MARKERS):
            continue
        if not any(m in line for m in PARSEABLE_LINE_MARKERS):
            continue

        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        if obj.get("isSidechain"):
            continue
        if not cwd and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if isinstance(obj.get("sessionId"), str):
            session_id = obj["sessionId"]

        rec_type = obj.get("type")
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")

        if rec_type == "user":
            if isinstance(content, str):
                cleaned = scrub_text(content, 240)
                if cleaned and not _is_noise_user_text(cleaned):
                    user_prompts.append(cleaned)
                    if CORRECTION_RE.search(cleaned):
                        corrections.append(cleaned)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_result":
                        if block.get("is_error"):
                            error_count += 1
                            had_recent_error = True
                        elif had_recent_error:
                            recovery_loops += 1
                            had_recent_error = False
                    elif block.get("type") == "text" and isinstance(block.get("text"), str):
                        cleaned = scrub_text(block["text"], 240)
                        if cleaned and not _is_noise_user_text(cleaned):
                            user_prompts.append(cleaned)
                            if CORRECTION_RE.search(cleaned):
                                corrections.append(cleaned)

        elif rec_type == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    tname = str(block.get("name", ""))
                    if tname:
                        tool_seq.append(tname)
                    inp = block.get("input")
                    if isinstance(inp, dict):
                        if "command" in inp:
                            cmd = scrub_text(str(inp["command"]), 80)
                            if cmd:
                                tool_targets.append(f"Bash:{cmd}")
                        elif "file_path" in inp:
                            fp = Path(str(inp["file_path"])).name
                            if fp:
                                tool_targets.append(f"{tname}:{fp}")

    if is_excluded_cwd(cwd, cfg.get("excluded_path_markers", [])):
        return new_offset, None

    if not user_prompts and not tool_seq:
        return new_offset, None

    distinct_tools = sorted(set(tool_seq))
    return new_offset, {
        "session_id": session_id,
        "cwd": scrub_text(cwd, 120),
        "user_prompts": user_prompts[:4],
        "tool_count": len(tool_seq),
        "distinct_tools": distinct_tools,
        "tool_sample": tool_targets[:8],
        "error_count": error_count,
        "recovery_loops": recovery_loops,
        "corrections": corrections[:3],
    }


def score_signals(
    sig: dict[str, Any],
    existing_keywords: set[str],
    seen_fingerprints: dict[str, int],
) -> tuple[int, list[str], str]:
    score = 0
    reasons: list[str] = []

    distinct_tools = sig["distinct_tools"]
    tool_count = sig["tool_count"]

    if tool_count >= 3 and len(distinct_tools) >= 2:
        score += 2
        reasons.append(f"{tool_count} tool steps across {', '.join(distinct_tools[:4])}")
    if tool_count >= 8:
        score += 1
        reasons.append("multi-step execution")
    if sig["recovery_loops"] >= 1:
        score += 2
        reasons.append(f"{sig['recovery_loops']} error-and-recovery loop(s)")
    if sig["corrections"]:
        score += 2
        reasons.append("explicit user workflow preference/correction")

    prompt_basis = " ".join(sig["user_prompts"][:2])
    slug = slugify(prompt_basis)
    fp_raw = f"{slug}|{'-'.join(distinct_tools[:5])}"
    fp = hashlib.sha1(fp_raw.encode("utf-8")).hexdigest()[:12]

    if seen_fingerprints.get(fp, 0) >= 1:
        score += 2
        reasons.append("repeated pattern across sessions")

    # Noise suppression: ignore trivial Q&A with few tool calls and no correction
    if tool_count < 3 and not sig["corrections"]:
        score = 0

    # Deduplicate against already-installed skill names when exact overlap is high
    slug_parts = set(slug.split("-"))
    if slug_parts and slug_parts.issubset(existing_keywords) and not sig["corrections"]:
        score -= 3

    return score, reasons, fp


def build_compact_digest(sig: dict[str, Any], max_chars: int) -> str:
    parts = [
        f"Project: {sig['cwd'] or 'unknown'}",
        f"Prompts: {' | '.join(sig['user_prompts'][:3])}",
        f"Tools ({sig['tool_count']}): {', '.join(sig['tool_sample'][:8])}",
    ]
    if sig["corrections"]:
        parts.append(f"User rules: {' | '.join(sig['corrections'])}")
    if sig["recovery_loops"]:
        parts.append(f"Fix loops: {sig['recovery_loops']} (errors={sig['error_count']})")
    digest = "\n".join(parts)
    return digest[:max_chars]


def scan_transcripts(
    projects_dir: Path = PROJECTS_DIR,
    deriver_dir: Path = DERIVER_DIR,
    skills_dir: Path = SKILLS_DIR,
    single_file: Path | None = None,
    days: int | None = None,
    baseline_only: bool = False,
) -> dict[str, Any]:
    ensure_dirs(deriver_dir)
    cfg = get_config(deriver_dir)
    state_file = deriver_dir / "state.json"
    queue_file = deriver_dir / "queue.json"
    rejected_file = deriver_dir / "rejected.json"

    state = load_json(state_file, {"files": {}, "fingerprints": {}})
    queue = load_json(queue_file, {"candidates": []})
    rejected = set(load_json(rejected_file, {"fingerprints": []}).get("fingerprints", []))
    files_state: dict[str, Any] = state.setdefault("files", {})
    seen_fps: dict[str, int] = state.setdefault("fingerprints", {})
    candidates: list[dict[str, Any]] = queue.setdefault("candidates", [])

    if single_file is not None:
        targets = [single_file] if single_file.exists() else []
    else:
        targets = sorted(projects_dir.rglob("*.jsonl")) if projects_dir.exists() else []

    cutoff_ts = time.time() - (days * 86400) if days is not None else None
    existing_keywords = load_skill_keywords(skills_dir)
    existing_queue_fps = {c.get("fingerprint") for c in candidates}
    scanned = 0
    added = 0

    for path in targets:
        try:
            st = path.stat()
        except OSError:
            continue

        key = str(path)
        prev = files_state.get(key)
        if cutoff_ts is not None and st.st_mtime < cutoff_ts:
            if prev is None and baseline_only:
                files_state[key] = {"size": st.st_size, "mtime": st.st_mtime, "offset": st.st_size}
            continue

        if baseline_only and prev is None and cutoff_ts is None:
            files_state[key] = {"size": st.st_size, "mtime": st.st_mtime, "offset": st.st_size}
            continue

        if prev and prev.get("size") == st.st_size and prev.get("mtime") == st.st_mtime:
            continue

        offset = int(prev.get("offset", 0)) if prev else 0
        try:
            new_offset, sig = extract_session_signals(path, offset, cfg)
        except OSError:
            continue

        files_state[key] = {"size": st.st_size, "mtime": st.st_mtime, "offset": new_offset}
        scanned += 1
        if not sig:
            continue

        score, reasons, fp = score_signals(sig, existing_keywords, seen_fps)
        seen_fps[fp] = seen_fps.get(fp, 0) + 1

        if fp in rejected or fp in existing_queue_fps:
            continue
        if score < cfg["min_score"]:
            continue

        suggested_name = slugify(" ".join(sig["user_prompts"][:2]))
        if (skills_dir / suggested_name).exists():
            continue

        cand = {
            "id": fp[:8],
            "fingerprint": fp,
            "suggested_name": suggested_name,
            "score": score,
            "reasons": reasons,
            "project": sig["cwd"],
            "session_id": sig["session_id"],
            "compact_digest": build_compact_digest(sig, cfg["max_digest_chars"]),
            "status": "pending_review",
            "created_at": utc_now_iso(),
        }

        if len(candidates) < cfg["max_queue"]:
            candidates.append(cand)
            existing_queue_fps.add(fp)
            added += 1
        else:
            lowest_idx = min(range(len(candidates)), key=lambda i: candidates[i].get("score", 0))
            if score > candidates[lowest_idx].get("score", 0):
                candidates[lowest_idx] = cand
                existing_queue_fps.add(fp)
                added += 1

    save_json(state_file, state)
    save_json(queue_file, queue)
    return {"scanned": scanned, "added": added, "queued": len(candidates)}


def approve_candidate(
    name_or_id: str,
    deriver_dir: Path = DERIVER_DIR,
    skills_dir: Path = SKILLS_DIR,
    lock_file: Path = LOCK_FILE,
) -> dict[str, Any]:
    pending_dir = deriver_dir / "pending"
    queue_file = deriver_dir / "queue.json"
    queue = load_json(queue_file, {"candidates": []})
    candidates: list[dict[str, Any]] = queue.get("candidates", [])

    # Resolve staged draft by exact folder name or matching candidate id
    target_name = name_or_id
    matched_cand = next((c for c in candidates if c.get("id") == name_or_id or c.get("suggested_name") == name_or_id), None)
    if matched_cand and not (pending_dir / target_name).exists():
        target_name = matched_cand["suggested_name"]

    staged = pending_dir / target_name
    skill_md = staged / "SKILL.md"
    if not skill_md.exists():
        raise FileNotFoundError(f"Staged draft not found: {skill_md}")

    content = skill_md.read_text(encoding="utf-8")
    if not content.lstrip().startswith("---"):
        raise ValueError("Draft SKILL.md must start with YAML frontmatter (---)")

    dest = skills_dir / target_name
    if dest.exists():
        raise FileExistsError(f"Live skill already exists and cannot be overwritten blindly: {dest}")

    shutil.copytree(staged, dest)
    shutil.rmtree(staged)

    lock_data = load_json(lock_file, {"version": 1, "skills": {}})
    lock_data.setdefault("skills", {})[target_name] = {
        "locked": True,
        "source": "derived-approved",
        "sha256": hash_skill_dir(dest),
        "locked_at": utc_now_iso(),
        "unlocked_until": None,
    }
    save_json(lock_file, lock_data)

    queue["candidates"] = [
        c for c in candidates if c.get("id") != name_or_id and c.get("suggested_name") != target_name
    ]
    save_json(queue_file, queue)
    return {"approved": target_name, "installed_to": str(dest), "locked": True}


def reject_candidate(name_or_id: str, deriver_dir: Path = DERIVER_DIR) -> dict[str, Any]:
    queue_file = deriver_dir / "queue.json"
    rejected_file = deriver_dir / "rejected.json"
    pending_dir = deriver_dir / "pending"

    queue = load_json(queue_file, {"candidates": []})
    rejected = load_json(rejected_file, {"fingerprints": []})
    fps = set(rejected.get("fingerprints", []))

    kept: list[dict[str, Any]] = []
    removed_names: list[str] = []
    for c in queue.get("candidates", []):
        if c.get("id") == name_or_id or c.get("suggested_name") == name_or_id:
            if c.get("fingerprint"):
                fps.add(c["fingerprint"])
            removed_names.append(c.get("suggested_name", name_or_id))
        else:
            kept.append(c)

    staged = pending_dir / name_or_id
    if staged.exists():
        shutil.rmtree(staged)
        removed_names.append(name_or_id)

    queue["candidates"] = kept
    rejected["fingerprints"] = sorted(fps)
    save_json(queue_file, queue)
    save_json(rejected_file, rejected)
    return {"rejected": sorted(set(removed_names))}


def set_lock_state(
    skill_name: str,
    locked: bool,
    minutes: int | None = None,
    skills_dir: Path = SKILLS_DIR,
    lock_file: Path = LOCK_FILE,
) -> dict[str, Any]:
    lock_data = load_json(lock_file, {"version": 1, "skills": {}})
    skills_map = lock_data.setdefault("skills", {})
    entry = skills_map.setdefault(
        skill_name,
        {"locked": locked, "source": "hand-written", "sha256": "", "locked_at": utc_now_iso(), "unlocked_until": None},
    )
    if locked:
        entry["locked"] = True
        entry["unlocked_until"] = None
        entry["locked_at"] = utc_now_iso()
        skill_dir = skills_dir / skill_name
        if skill_dir.exists():
            entry["sha256"] = hash_skill_dir(skill_dir)
    else:
        if minutes is not None and minutes > 0:
            until = datetime.fromtimestamp(time.time() + minutes * 60, tz=timezone.utc).isoformat(timespec="seconds")
            entry["unlocked_until"] = until
            entry["locked"] = True
        else:
            entry["locked"] = False
            entry["unlocked_until"] = None
    save_json(lock_file, lock_data)
    return {"skill": skill_name, **entry}


def verify_locks(skills_dir: Path = SKILLS_DIR, lock_file: Path = LOCK_FILE) -> dict[str, Any]:
    lock_data = load_json(lock_file, {"version": 1, "skills": {}})
    drifted: list[str] = []
    ok = 0
    for name, meta in lock_data.get("skills", {}).items():
        if not meta.get("locked"):
            continue
        skill_dir = skills_dir / name
        if not skill_dir.exists():
            drifted.append(f"{name}: missing")
            continue
        cur = hash_skill_dir(skill_dir)
        if meta.get("sha256") and cur != meta["sha256"]:
            drifted.append(f"{name}: modified outside lock")
        else:
            ok += 1
    return {"ok": ok, "drifted": drifted}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Claude skill-deriver and curator lock CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize locks and baseline history")
    p_init.add_argument("--days", type=int, default=7)

    p_scan = sub.add_parser("scan", help="Incrementally scan transcripts (0 tokens)")
    p_scan.add_argument("--file", type=Path, default=None)
    p_scan.add_argument("--days", type=int, default=None)

    sub.add_parser("status", help="Show queued candidates, staged drafts, and locks")

    p_app = sub.add_parser("approve", help="Promote staged draft to live skill and lock it")
    p_app.add_argument("target")

    p_rej = sub.add_parser("reject", help="Dismiss candidate or delete staged draft")
    p_rej.add_argument("target")

    p_lock = sub.add_parser("lock", help="Lock or re-hash an installed skill")
    p_lock.add_argument("skill")

    p_unlock = sub.add_parser("unlock", help="Temporarily unlock a skill for manual edit")
    p_unlock.add_argument("skill")
    p_unlock.add_argument("--minutes", type=int, default=30)

    sub.add_parser("verify-locks", help="Check SHA-256 hashes of locked skills")

    args = parser.parse_args(argv)
    ensure_dirs()

    if args.cmd == "init":
        save_json(CONFIG_FILE, get_config())
        locks = sync_curator_locks()
        scan_transcripts(days=args.days, baseline_only=True)
        print(json.dumps({"initialized": True, "locked_skills": locks["total"], "queue": load_json(QUEUE_FILE, {"candidates": []})}, indent=2))
        return 0
    if args.cmd == "scan":
        res = scan_transcripts(single_file=args.file, days=args.days)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "status":
        queue = load_json(QUEUE_FILE, {"candidates": []})
        staged = sorted(p.name for p in PENDING_DIR.iterdir() if p.is_dir()) if PENDING_DIR.exists() else []
        locks = load_json(LOCK_FILE, {"skills": {}}).get("skills", {})
        locked_count = sum(1 for v in locks.values() if v.get("locked"))
        print(json.dumps({"candidates": queue.get("candidates", []), "staged_drafts": staged, "locked_skills": locked_count}, indent=2))
        return 0
    if args.cmd == "approve":
        print(json.dumps(approve_candidate(args.target), indent=2))
        return 0
    if args.cmd == "reject":
        print(json.dumps(reject_candidate(args.target), indent=2))
        return 0
    if args.cmd == "lock":
        print(json.dumps(set_lock_state(args.skill, locked=True), indent=2))
        return 0
    if args.cmd == "unlock":
        print(json.dumps(set_lock_state(args.skill, locked=False, minutes=args.minutes), indent=2))
        return 0
    if args.cmd == "verify-locks":
        print(json.dumps(verify_locks(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
