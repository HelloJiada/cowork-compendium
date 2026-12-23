import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, config, dispatch, sessions
from tests._helpers import patch_unpaused_team


class PiDispatchBudgetTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.team = config.load_team()
        self.team["pm"] = "codex"
        self.team["dispatch_prompts"]["member_prefixes"] = {}
        self.script = self.root / "fake_pi.py"

    def _write_worker(self, steps, input_tokens, final_delay=0):
        self.script.write_text(
            "#!/usr/bin/env python3\n"
            + dedent(f"""
                import json
                import sys
                import time

                def reply(text, tokens):
                    message = {{
                        "role": "assistant",
                        "content": [{{"type": "text", "text": text}}],
                        "usage": {{"input": tokens, "output": 1}},
                    }}
                    print(json.dumps({{"type": "message_end", "message": message}}), flush=True)

                session_id = sys.argv[sys.argv.index("--session-id") + 1]
                print(json.dumps({{"type": "session", "id": session_id}}), flush=True)
                for index in range({steps}):
                    reply(f"PART_{{index}}", {input_tokens})
                    time.sleep(0.05)
                time.sleep({final_delay})
                reply("FINISHED", 100)
            """),
            encoding="utf-8",
        )
        self.script.chmod(0o755)

    def _dispatch(self, task_kind="research", **kwargs):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value=str(self.script)):
            return dispatch.dispatch_cli(
                "xiaolongbao", "任务", reviewer="deepseek", task_kind=task_kind, task_profile="research",
                cwd=str(self.root), terminal=False, **kwargs,
            )

    def test_task_id_is_required(self):
        for task_kind in ("research", "novel_writing"):
            with self.subTest(task_kind=task_kind):
                result = self._dispatch(task_kind=task_kind)
                self.assertTrue(result.startswith("[ERROR]"), result)
                self.assertIn("task_id", result)

    def test_bound_dispatch_finishes_after_more_than_fifteen_steps(self):
        self._write_worker(18, 100)
        result = self._dispatch(
            task_id="task-many-steps", main_cli="deepseek", main_session_id="main-pi",
        )
        record = sessions.get_task_session("task-many-steps")
        self.assertIsNotNone(record, result)
        self.assertEqual(result, f"FINISHED\n\n[session_id: {record['session_id']}]")
        self.assertEqual(record["status"], "completed")
        self.assertEqual(budget.summarize()["by_outcome"], {"ok": 1})
        self.assertEqual(budget.summarize()["totals"]["output_tokens"], 19)

    def test_background_dispatch_finishes_after_more_than_150k_input_tokens(self):
        self._write_worker(4, 40_000)
        result = self._dispatch(task_id="task-many-tokens", _background=True)
        record = sessions.get_task_session("task-many-tokens")
        self.assertIsNotNone(record, result)
        self.assertEqual(result, f"FINISHED\n\n[session_id: {record['session_id']}]")
        self.assertEqual(record["context_tokens"], 101)
        self.assertEqual(budget.summarize()["by_outcome"], {"ok": 1})
        self.assertEqual(budget.summarize()["totals"]["input_tokens"], 160_100)

    def test_explicit_timeout_still_stops_worker_and_preserves_session_id(self):
        self._write_worker(3, 100, final_delay=5)
        result = self._dispatch(task_id="task-timeout", timeout_sec=1)
        record = sessions.get_task_session("task-timeout")
        self.assertIn("执行超时（>1s）", result)
        self.assertIsNotNone(record, result)
        self.assertIn(f"[session_id: {record['session_id']}]", result)
        self.assertEqual(record["status"], "timeout")
        self.assertEqual(budget.summarize()["totals"]["input_tokens"], 300)

    def test_novel_writing_keeps_its_route(self):
        self._write_worker(4, 40_000)
        result = self._dispatch(task_kind="novel_writing", task_id="task-novel")
        record = sessions.get_task_session("task-novel")
        self.assertIsNotNone(record, result)
        self.assertEqual(result, f"FINISHED\n\n[session_id: {record['session_id']}]")
        self.assertEqual(record["model"], "gemini-pro")
        self.assertEqual(record["effort"], "medium")


if __name__ == "__main__":
    unittest.main()
