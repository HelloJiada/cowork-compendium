import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, cli, config, dispatch, sessions, terminal
from tests._helpers import patch_unpaused_team


class InteractiveP1Tests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.team = config.load_team()
        self.team["pm"] = "codex"
        self.team["dispatch_prompts"]["member_prefixes"] = {}
        self.sid = "33333333-3333-3333-3333-333333333333"
        folder = self.root / ".pi" / "agent" / "sessions" / "--test--"
        folder.mkdir(parents=True)
        self.sfile = folder / f"2026-12-19T00-00-00-000Z_{self.sid}.jsonl"

    def _seed_task(self, **extra):
        self.sfile.write_text(
            json.dumps({"type": "session", "id": self.sid, "cwd": str(self.root)}) + "\n"
            + json.dumps({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "旧任务"}]}}) + "\n",
            encoding="utf-8",
        )
        sessions.record_task_session(
            "task-p1", member="xiaolongbao", protocol="pi", session_id=self.sid,
            session_file=str(self.sfile), cwd=str(self.root), status="completed",
            model=extra.pop("model", "gemini-pro"), effort=extra.pop("effort", "low"), **extra,
        )

    def _patched_dispatch(self, prompt, *, append_rows=None, task_kind="research", task_id="task-p1", allow_cache=False, **kwargs):
        def fake_open(command):
            if "--session-id " in command and task_id != "task-p1":
                sid = command.split("--session-id ", 1)[1].split()[0]
                self.sfile = self.sfile.with_name(f"fixture_{sid}.jsonl")
                self.sfile.write_text(json.dumps({"type": "session", "id": sid, "cwd": str(self.root)}) + "\n")
            return {"macos_window_id": "820", "tty": "/dev/ttys083", "term_session_id": "P1-TERM-1"}

        def fake_send(window_id, text):
            rows = append_rows or [
                {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "P1_REPLY"}],
                        "usage": {"input": 500, "output": 20, "cacheRead": 100},
                    },
                },
            ]
            existing = self.sfile.read_text(encoding="utf-8") if self.sfile.is_file() else ""
            self.sfile.write_text(
                existing + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8",
            )

        with patch.object(Path, "home", return_value=self.root), \
             patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(terminal, "open_new_terminal", side_effect=fake_open) as opened, \
             patch.object(terminal, "read_terminal_contents", return_value="pi ❯"), \
             patch.object(terminal, "send_terminal_input", side_effect=fake_send), \
             patch.object(terminal, "wait_pi_session_file", side_effect=lambda *a, **k: self.sfile), \
             patch.object(terminal, "close_terminal_window") as closed, \
             patch.object(terminal, "window_exists", return_value=False):
            result = dispatch.dispatch_cli(
                "xiaolongbao", prompt, task_kind=task_kind, cwd=str(self.root),
                terminal=True, task_id=task_id, allow_cache=allow_cache, **kwargs,
            )
        return result, opened, closed

    def test_large_context_resumes_original_interactive_session(self):
        self._seed_task(context_tokens=200_000)
        with patch.dict(os.environ, {"COWORK_INTERACTIVE_MAX_CONTEXT_TOKENS": "100"}):
            result, opened, _ = self._patched_dispatch("继续任务")
        self.assertIn("P1_REPLY", result)
        opened.assert_called_once()
        command = opened.call_args.args[0]
        self.assertIn(f"--session {self.sfile}", command)
        self.assertNotIn("--session-id", command)
        record = sessions.get_task_session("task-p1")
        self.assertEqual(record["session_id"], self.sid)
        self.assertEqual(record["session_file"], str(self.sfile))
        self.assertEqual(record["context_tokens"], 620)

    def test_novel_writing_resumes_large_context_with_medium_effort(self):
        self._seed_task(context_tokens=200_000)
        result, opened, _ = self._patched_dispatch("继续任务", task_kind="novel_writing")
        self.assertIn("P1_REPLY", result)
        opened.assert_called_once()
        self.assertIn(f"--session {self.sfile}", opened.call_args.args[0])
        self.assertIn("--thinking medium", opened.call_args.args[0])
        self.assertEqual(sessions.get_task_session("task-p1")["effort"], "medium")

    def test_compacted_session_file_resumes_original_session(self):
        self._seed_task(context_tokens=125_000)
        rows = self.sfile.read_text(encoding="utf-8").splitlines()
        old_message = json.loads(rows[-1])
        old_message.update(id="first-kept", parentId=None)
        compaction = {
            "type": "compaction", "id": "compact-1", "parentId": "first-kept",
            "firstKeptEntryId": "first-kept", "tokensBefore": 125_000, "summary": "旧任务摘要",
        }
        self.sfile.write_text(
            "\n".join((rows[0], json.dumps(old_message), json.dumps(compaction))) + "\n", encoding="utf-8",
        )

        result, opened, _ = self._patched_dispatch("从摘要继续")
        self.assertIn("P1_REPLY", result)
        self.assertIn(f"--session {self.sfile}", opened.call_args.args[0])
        self.assertNotIn("--session-id", opened.call_args.args[0])
        record = sessions.get_task_session("task-p1")
        self.assertEqual(record["session_id"], self.sid)
        self.assertEqual(record["session_file"], str(self.sfile))
        self.assertEqual(record["context_tokens"], 620)
        self.assertEqual(json.loads(self.sfile.read_text().splitlines()[2]), compaction)

    def test_resume_model_mismatch_keeps_stored_model_and_records_note(self):
        self._seed_task(model="gemini-stored", effort="low")
        result, opened, _ = self._patched_dispatch("继续任务")
        self.assertIn("P1_REPLY", result)
        command = opened.call_args.args[0]
        self.assertIn("--model gemini-stored", command)
        record = sessions.get_task_session("task-p1")
        self.assertIn("resume_model_override:", record["last_note"])
        self.assertEqual(record["attempt_count"], 2)
        self.assertEqual(record["model"], "gemini-stored")
        self.assertEqual(record["context_tokens"], 620)
        attempts = record["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[-1]["status"], "completed")

    def test_user_interjection_is_reported_and_ledger_linked(self):
        self._seed_task()
        rows = [
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "派单任务"}]}},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "用户半路插话"}]}},
            {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "P1_REPLY"}]}},
        ]
        result, _, _ = self._patched_dispatch("派单任务", append_rows=rows)
        self.assertIn("P1_REPLY", result)
        self.assertIn("检测到用户插话", result)
        record = sessions.get_task_session("task-p1")
        self.assertIn("user_interjected", record["last_note"])
        snapshot = budget.ledger_snapshot()
        attempt = [row for row in snapshot["attempts"] if row.get("task_id") == "task-p1"][-1]
        self.assertEqual(attempt["task_id"], "task-p1")
        self.assertEqual(attempt["session_id"], self.sid)
        self.assertEqual(attempt["member"], "xiaolongbao")

    def test_task_and_terminal_registry_prune(self):
        self._seed_task()
        path = Path(sessions.TASK_SESSIONS_FILE)
        data = json.loads(path.read_text(encoding="utf-8"))
        next(iter(data["tasks"].values()))["updated_ts"] = 1.0
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(sessions.prune_task_sessions(30), 1)
        self.assertIsNone(sessions.get_task_session("task-p1"))

        terminal.acquire_terminal_lock(
            "tmux:test:@1", member="xiaolongbao", session="test", window_id="@1", window_name="w1",
        )
        terminal.release_terminal_lock("tmux:test:@1")
        tpath = Path(terminal.TERMINALS_FILE)
        tdata = json.loads(tpath.read_text(encoding="utf-8"))
        tdata["terminals"]["tmux:test:@1"]["locked_at"] = "2020-01-01T00:00:00+0800"
        tdata["terminals"]["tmux:test:@1"]["released_at"] = "2020-01-01T00:00:01+0800"
        tpath.write_text(json.dumps(tdata, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(terminal.prune_terminals(30), 1)
        terminal.acquire_terminal_lock(
            "tmux:test:@2", member="xiaolongbao", session="test", window_id="@2", window_name="w2",
        )
        self.assertEqual(terminal.prune_terminals(0), 0)
        self.assertEqual(len(terminal.list_terminals()), 1)

    def test_interactive_cache_hit_skips_opening_terminal(self):
        fingerprint = {"git_head": "head", "dirty_sha256": "0" * 64, "dirty_files": 0}
        with patch("cowork.cli.workspace_fingerprint", return_value=fingerprint):
            first, opened, _ = self._patched_dispatch(
                "缓存任务", task_kind="writing", task_id="task-cache", allow_cache=True,
            )
            second, opened2, _ = self._patched_dispatch(
                "缓存任务", task_kind="writing", task_id="task-cache", allow_cache=True,
            )
        self.assertIn("P1_REPLY", first)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened2.call_count, 0)
        self.assertEqual(second, "P1_REPLY\n\n[cached: true]")
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["cache_hits"], 1)
        self.assertEqual(summary["totals"]["calls"], 1)

    def test_interjection_abort_policy_and_delete_task_cli(self):
        self._seed_task()
        rows = [
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "派单任务"}]}},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "用户打断"}]}},
        ]
        with patch.dict(os.environ, {"COWORK_INTERACTIVE_INTERJECTION_POLICY": "abort"}):
            result, _, closed = self._patched_dispatch("派单任务", append_rows=rows)
        self.assertIn("[ERROR]", result)
        self.assertIn("检测到用户插话", result)
        closed.assert_called_once()
        record = sessions.get_task_session("task-p1")
        self.assertEqual(record["status"], "error")
        self.assertIn("user_interjected", record["last_note"])

        from contextlib import redirect_stdout
        import io
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["sessions", "tasks", "--delete-task", "task-p1", "--json"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])
        self.assertIsNone(sessions.get_task_session("task-p1"))


if __name__ == "__main__":
    unittest.main()
