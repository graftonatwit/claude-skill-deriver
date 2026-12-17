---
name: derive-skills
description: Review, approve, or reject reusable Claude skills derived cheaply from chat history, and manage curator locks protecting hand-written skills. Use when the user runs /derive-skills, asks to check pending skill candidates, or wants to lock/verify skills.
---

# Derive Skills (Low-Token Review Gate + Curator Lock)

Keep token usage minimal. **Never** read raw `~/.claude/projects/**/*.jsonl` files directly — use the local 0-token pre-filter (`deriver.py`) and its compact digests (`queue.json`) only.

## 1. Check Queue & Status

Run:
```bash
python ~/.claude/skill-deriver/deriver.py status
```

If the user explicitly asks to scan recent history right now, run:
```bash
python ~/.claude/skill-deriver/deriver.py scan --days 7
```

If there are no candidates in `queue.json` and no staged drafts in `~/.claude/skill-deriver/pending/`, tell the user nothing is queued yet and stop.

## 2. Draft Lazily into Staging (Never Live Skills)

Pick the candidate the user wants to review (or the top-scored one). Using **only** its `compact_digest`, `reasons`, and `project` from `queue.json`:
1. Check existing skills in `~/.claude/skills/` names to avoid overlap.
2. Draft a concise, reusable `SKILL.md` (with `name` and `description` YAML frontmatter, clear trigger conditions, and concrete steps) into:
   `~/.claude/skill-deriver/pending/<suggested_name>/SKILL.md`
3. **Never** write directly into `~/.claude/skills/`.

## 3. Human Review Gate (Required)

Show the user:
- Why it was flagged (`reasons` + `score`)
- The drafted `SKILL.md` content

Then ask with `AskUserQuestion`:
- `Approve & lock (Recommended)` — promotes to `~/.claude/skills/<name>/` and adds a SHA-256 curator lock
- `Edit draft` — revise `pending/<name>/SKILL.md` per user feedback, then re-ask
- `Reject` — deletes draft and suppresses future repeats of that pattern

On explicit approval:
```bash
python ~/.claude/skill-deriver/deriver.py approve "<suggested_name>"
```

On rejection:
```bash
python ~/.claude/skill-deriver/deriver.py reject "<suggested_name>"
```

## 4. Curator Lock Rules

- Hand-written and approved derived skills are locked in `curator-lock.json` and enforced by `PreToolUse` (`lock_guard.py`).
- Never bypass or unlock a locked skill yourself. If the user explicitly wants to modify a locked skill, tell them to run:
  `! python ~/.claude/skill-deriver/deriver.py unlock <skill-name>`
  and after edits:
  `! python ~/.claude/skill-deriver/deriver.py lock <skill-name>`
