"""Focused tests for post-exit resume hints."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hydra_cli.clients import LaunchOptions
from hydra_cli.resume import build_resume_hint


class ResumeHintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {"HOME": str(self.home)}
        self.started = time.time() - 1
        self.cwd = str(self.home / "project")
        (self.home / "project").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _touch(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
        now = time.time()
        os.utime(path, (now, now))
        return path

    def test_claude_uses_latest_session_id(self):
        uid = "0581eca3-7394-4602-98d2-f9443ebfb13b"
        self._touch(self.home / "hydra-claude" / "projects" / "-home-project" / f"{uid}.jsonl")
        self.env["CLAUDE_CONFIG_DIR"] = str(self.home / "hydra-claude")
        hint = build_resume_hint(
            "claude",
            self.env,
            self.cwd,
            LaunchOptions(bypass=True),
            "crucible",
            "crucible",
            self.started,
        )
        self.assertEqual(hint, f"hydra claude --bypass --resume {uid}")

    def test_claude_falls_back_to_continue(self):
        hint = build_resume_hint("claude", self.env, self.cwd, LaunchOptions(), "crucible", "crucible", self.started)
        self.assertEqual(hint, "hydra claude --continue")

    def test_codex_uses_latest_session_id(self):
        uid = "01a2907b-359e-74a1-be57-ab531a645db7"
        self._touch(
            self.home / ".codex" / "sessions" / "2026" / "12" / "19" / f"rollout-2026-12-19T17-45-23-{uid}.jsonl"
        )
        hint = build_resume_hint("codex", self.env, self.cwd, LaunchOptions(bypass=True), "crucible", "crucible", self.started)
        self.assertEqual(hint, f"hydra codex --bypass resume {uid}")

    def test_qwen_uses_latest_session_id(self):
        uid = "4e4f2eea-4dda-4404-a856-eb3887a81e8b"
        self._touch(self.home / ".qwen" / "projects" / "-tmp-project" / "chats" / f"{uid}.jsonl")
        hint = build_resume_hint("qwen", self.env, self.cwd, LaunchOptions(bypass=True), "crucible", "crucible", self.started)
        self.assertEqual(hint, f"hydra qwen --bypass --resume {uid}")

    def test_agy_uses_last_conversation_for_cwd(self):
        uid = "f050a5d6-07ec-4f87-bee0-d50d077aa121"
        path = self.home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({self.cwd: uid}))
        hint = build_resume_hint("agy", self.env, self.cwd, LaunchOptions(), "crucible", "crucible", self.started)
        self.assertEqual(hint, f"hydra agy --conversation {uid}")

    def test_other_clients_have_working_continue_or_resume_commands(self):
        expected = {
            "pi": "hydra pi --continue",
            "omp": "hydra omp --continue",
            "opencode": "hydra opencode --continue",
            "aider": "hydra aider --restore-chat-history",
            "goose": "hydra goose session --resume",
        }
        for client, command in expected.items():
            with self.subTest(client=client):
                hint = build_resume_hint(client, self.env, self.cwd, LaunchOptions(), "crucible", "crucible", self.started)
                self.assertEqual(hint, command)

    def test_provider_model_and_project_are_preserved(self):
        hint = build_resume_hint(
            "opencode",
            self.env,
            self.cwd,
            LaunchOptions(provider="crucible", model="crucible", bypass=True, project="/tmp/app"),
            "crucible",
            "ollama",
            self.started,
        )
        self.assertEqual(
            hint,
            "hydra opencode --provider crucible --model crucible --bypass --project /tmp/app --continue",
        )

    def test_noninteractive_launch_has_no_hint(self):
        hint = build_resume_hint(
            "claude",
            self.env,
            self.cwd,
            LaunchOptions(passthrough=["-p", "hello"]),
            "crucible",
            "crucible",
            self.started,
        )
        self.assertIsNone(hint)


if __name__ == "__main__":
    unittest.main()
