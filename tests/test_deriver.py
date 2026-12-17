#!/usr/bin/env python3
"""Unit tests for skill-deriver pre-filter, staging gate, and curator lock."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import deriver
import lock_guard
import session_start


class TestSkillDeriver(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.skills = self.root / "skills"
        self.agents_skills = self.root / "agents_skills"
        self.projects = self.root / "projects"
        self.deriver_dir = self.root / "skill-deriver"
        self.skills.mkdir(parents=True)
        self.agents_skills.mkdir(parents=True)
        self.projects.mkdir(parents=True)
        self.deriver_dir.mkdir(parents=True)
        (self.deriver_dir / "pending").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_jsonl(self, rel_path: str, records: list[dict]) -> Path:
        p = self.projects / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return p

    def test_incremental_scan_scrubs_secrets_and_skips_sensitive_dirs(self) -> None:
        # Sensitive dir should be skipped completely
        self._write_jsonl(
            "vault/priv.jsonl",
            [
                {"type": "user", "cwd": "C:\\Users\\example\\Documents\\Second-Brain\\02-personal", "message": {"role": "user", "content": "Always format my private journal with sk-secret1234567890123456"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "a.md"}}, {"type": "tool_use", "name": "Write", "input": {"file_path": "b.md"}}, {"type": "tool_use", "name": "Bash", "input": {"command": "echo ok"}}]}},
            ],
        )
        # Normal repo with workflow + error recovery + secret in prompt
        tfile = self._write_jsonl(
            "app/sess1.jsonl",
            [
                {"type": "attachment", "attachment": {"huge": "x" * 5000}},
                {"type": "user", "cwd": "C:\\Users\\example\\repo\\demo-app", "message": {"role": "user", "content": "Always run npx expo lint before commit and skip token sk-1234567890abcdef1234"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "npx expo lint"}}, {"type": "tool_use", "name": "Edit", "input": {"file_path": "App.tsx"}}]}},
                {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "is_error": True, "content": "lint failed"}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "npx tsc --noEmit"}}]}},
                {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "is_error": False, "content": "ok"}]}},
            ],
        )

        res1 = deriver.scan_transcripts(projects_dir=self.projects, deriver_dir=self.deriver_dir, skills_dir=self.skills)
        self.assertEqual(res1["queued"], 1)
        q = deriver.load_json(self.deriver_dir / "queue.json", {})
        digest = q["candidates"][0]["compact_digest"]
        self.assertNotIn("sk-1234567890abcdef1234", digest)
        self.assertIn("[REDACTED_KEY]", digest)
        self.assertNotIn("02-personal", digest)

        # Second scan with no file changes should scan 0 files
        res2 = deriver.scan_transcripts(projects_dir=self.projects, deriver_dir=self.deriver_dir, skills_dir=self.skills)
        self.assertEqual(res2["scanned"], 0)
        self.assertTrue(tfile.exists())

    def test_approve_promotes_and_locks_and_guard_blocks_mutation(self) -> None:
        hand = self.skills / "my-handwritten"
        hand.mkdir()
        (hand / "SKILL.md").write_text("---\nname: my-handwritten\ndescription: hand\n---\nbody\n", encoding="utf-8")

        lock_file = self.deriver_dir / "curator-lock.json"
        deriver.sync_curator_locks(skills_dir=self.skills, lock_file=lock_file)

        # Draft a skill in pending/
        staged = self.deriver_dir / "pending" / "expo-precheck"
        staged.mkdir(parents=True)
        (staged / "SKILL.md").write_text("---\nname: expo-precheck\ndescription: Run lint and typecheck\n---\n# Steps\n", encoding="utf-8")

        out = deriver.approve_candidate("expo-precheck", deriver_dir=self.deriver_dir, skills_dir=self.skills, lock_file=lock_file)
        self.assertTrue(out["locked"])
        self.assertTrue((self.skills / "expo-precheck" / "SKILL.md").exists())
        self.assertFalse(staged.exists())

        # PreToolUse blocks editing locked hand-written or approved skill
        deny = lock_guard.evaluate_pretooluse(
            {"tool_name": "Edit", "tool_input": {"file_path": str(hand / "SKILL.md")}},
            skills_dir=self.skills,
            agents_skills_dir=self.agents_skills,
            deriver_dir=self.deriver_dir,
            lock_file=lock_file,
        )
        self.assertEqual(deny["hookSpecificOutput"]["permissionDecision"], "deny")

        # PreToolUse blocks Bash unlock attempt
        deny_bash = lock_guard.evaluate_pretooluse(
            {"tool_name": "Bash", "tool_input": {"command": "python ~/.claude/skill-deriver/deriver.py unlock my-handwritten"}},
            skills_dir=self.skills,
            agents_skills_dir=self.agents_skills,
            deriver_dir=self.deriver_dir,
            lock_file=lock_file,
        )
        self.assertEqual(deny_bash["hookSpecificOutput"]["permissionDecision"], "deny")

        # Unlocking allows edit; re-locking verifies SHA
        deriver.set_lock_state("my-handwritten", locked=False, minutes=10, skills_dir=self.skills, lock_file=lock_file)
        allow = lock_guard.evaluate_pretooluse(
            {"tool_name": "Edit", "tool_input": {"file_path": str(hand / "SKILL.md")}},
            skills_dir=self.skills,
            agents_skills_dir=self.agents_skills,
            deriver_dir=self.deriver_dir,
            lock_file=lock_file,
        )
        self.assertEqual(allow, {})
        ver = deriver.verify_locks(skills_dir=self.skills, lock_file=lock_file)
        self.assertEqual(ver["drifted"], [])

    def test_session_start_reports_only_when_queue_nonempty(self) -> None:
        self.assertIsNone(session_start.build_startup_payload(self.deriver_dir))
        deriver.save_json(self.deriver_dir / "queue.json", {"candidates": [{"id": "abc123", "suggested_name": "expo-check"}]})
        payload = session_start.build_startup_payload(self.deriver_dir)
        self.assertIsNotNone(payload)
        self.assertIn("/derive-skills", payload["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
