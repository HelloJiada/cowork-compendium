import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, cache, config, dispatch, reviews, sessions
from tests._helpers import patch_unpaused_team


class SessionPolicyTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name)
        self.team = config.load_team()
        self.team["pm"] = "codex"
        self.calls = []
        self.timeouts = []
        self.response_id = None
        self.returncode = 0
        self.native_errors = []
        self.usage = {"input": 40, "output": 2, "cacheRead": 0}
        self.home = self.cwd / "home"
        home_patch = patch.object(Path, "home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def _fake_run(self, command, **kwargs):
        self.calls.append(list(command))
        self.timeouts.append(kwargs["timeout_sec"])
        if "--session" in command:
            session_file = Path(command[command.index("--session") + 1])
            sid = session_file.stem.removeprefix("fixture_")
        else:
            sid = command[command.index("--session-id") + 1]
            session_file = self.home / ".pi" / "agent" / "sessions" / "--fixture--" / f"fixture_{sid}.jsonl"
            session_file.parent.mkdir(parents=True, exist_ok=True)
            if not session_file.exists():
                session_file.write_text(json.dumps({"type": "session", "id": sid}) + "\n")
        if self.returncode:
            return subprocess.CompletedProcess(command, self.returncode, "", "session not found")
        sid = self.response_id or sid
        events = [
            {"type": "session", "id": sid},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": f"ok:{sid}"}],
                    "usage": self.usage,
                },
            },
            {
                "type": "agent_end",
                "messages": [{
                    "role": "assistant",
                    "content": [{"type": "text", "text": f"ok:{sid}"}],
                    "usage": self.usage,
                }],
            },
        ]
        message = events[1]["message"]
        native_exit = 0
        if self.native_errors:
            code, native_exit = self.native_errors.pop(0)
            message.update(stopReason="error", errorMessage=f"Native response failed verification: [{code}]", content=[])
            events[-1]["messages"] = [message]
        with session_file.open("a", encoding="utf-8") as stream:
            for row in ({"role": "user", "content": command[-1]}, message):
                stream.write(json.dumps({"type": "message", "message": row}) + "\n")
        return subprocess.CompletedProcess(command, native_exit, "\n".join(json.dumps(e) for e in events), "")

    def _dispatch(self, task_kind="research", main_session_id="session-policy-main", **kwargs):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(dispatch, "_run_command", side_effect=self._fake_run):
            return dispatch.dispatch_cli(
                "xiaolongbao", "任务", task_kind=task_kind,
                cwd=str(self.cwd), terminal=False,
                main_cli="deepseek" if main_session_id else None, main_session_id=main_session_id,
                **kwargs,
            )

    def _binding(self):
        rows = [
            row for row in sessions.list_bindings()
            if row.get("main_session_id") == "session-policy-main"
            and row.get("worker") == "xiaolongbao"
        ]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _rewrite_binding(self, updater):
        path = Path(sessions._bindings_path())
        data = json.loads(path.read_text(encoding="utf-8"))
        for key, record in data["bindings"].items():
            if (
                record.get("main_session_id") == "session-policy-main"
                and record.get("worker") == "xiaolongbao"
            ):
                updater(record)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_task_id_reuse_change_fresh_and_large_context(self):
        first = self._dispatch(task_id="task-A")
        sid1 = self._binding()["session_id"]
        self.assertIn(sid1, first)
        self.assertEqual(self._binding()["last_task_id"], "task-A")

        second = self._dispatch(task_id="task-A")
        self.assertIn(sid1, second)
        self.assertEqual(self._binding()["session_id"], sid1)
        self.assertEqual(self._binding()["turns"], 2)

        third = self._dispatch(task_id="task-B")
        sid2 = self._binding()["session_id"]
        self.assertNotEqual(sid2, sid1)
        self.assertIn(sid2, third)
        self.assertEqual(self._binding()["last_task_id"], "task-B")
        self.assertIn("task_id_changed:task-A->task-B", self._binding()["last_rebuilt_reason"])

        fourth = self._dispatch(task_id="task-B", fresh_session=True)
        sid3 = self._binding()["session_id"]
        self.assertNotEqual(sid3, sid2)
        self.assertIn(sid3, fourth)
        self.assertEqual(self._binding()["last_rebuilt_reason"], "fresh_session")

        self.usage = {"input": 80_000, "output": 20, "cacheRead": 40_000}
        self._dispatch(task_id="task-B")
        entry = sessions.get_task_session("task-B")
        self.assertEqual(entry["context_tokens"], 120_020)
        self.assertEqual(self._binding()["context_tokens"], 120_020)
        session_file = Path(entry["session_file"])

        self.usage = {"input": 8_000, "output": 20, "cacheRead": 1_000}
        with patch.dict(os.environ, {"COWORK_SESSION_MAX_CONTEXT_TOKENS": "100"}):
            result = self._dispatch(task_id="task-B")
        self.assertIn(f"ok:{sid3}", result)
        self.assertEqual(self.calls[-1][self.calls[-1].index("--session") + 1], str(session_file))
        self.assertNotIn("--session-id", self.calls[-1])
        self.assertEqual(len(self.calls), 6)
        entry = sessions.get_task_session("task-B")
        self.assertEqual(entry["session_id"], sid3)
        self.assertEqual(entry["session_file"], str(session_file))
        self.assertEqual(entry["context_tokens"], 9_020)
        self.assertEqual(self._binding()["context_tokens"], 9_020)

    def test_legacy_binding_with_large_context_keeps_original_session(self):
        self.usage = {"input": 120_000, "output": 20}
        self._dispatch(task_id="task-A")
        entry = sessions.get_task_session("task-A")
        sessions.delete_task_session("task-A")

        result = self._dispatch(task_id="task-A")
        self.assertIn(f"ok:{entry['session_id']}", result)
        self.assertEqual(self._binding()["session_id"], entry["session_id"])
        self.assertEqual(self._binding()["context_tokens"], 120_020)
        self.assertEqual(len(self.calls), 2)

    def test_task_resumes_after_switch_and_adopts_for_new_main(self):
        self._dispatch(task_id="task-A")
        sid = sessions.get_task_session("task-A")["session_id"]
        self._dispatch(task_id="task-B")
        resumed = self._dispatch(task_id="task-A", main_session_id="new-main")
        self.assertIn(sid, resumed)
        self.assertIn("--session", self.calls[-1])
        binding = next(row for row in sessions.list_bindings() if row["main_session_id"] == "new-main")
        self.assertEqual(binding["session_id"], sid)
        entry = sessions.get_task_session("task-A")
        self.assertEqual(entry["owner_main"]["main_session_id"], "new-main")
        self.assertEqual(entry["last_note"], "adopted")

    def test_task_resumes_through_job_entry_without_main_identity(self):
        self._dispatch(task_id="task-A")
        sid = sessions.get_task_session("task-A")["session_id"]
        payload = {"kind": "cli", "request": {
            "member": "xiaolongbao", "prompt": "继续", "task_kind": "research",
            "cwd": str(self.cwd), "task_id": "task-A", "terminal": False,
        }}
        with patch.object(sys, "stdin", StringIO(json.dumps(payload))), \
             patch.object(reviews, "database"), \
             patch.object(reviews, "_write_job_artifacts") as artifacts, \
             patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(dispatch, "_run_command", side_effect=self._fake_run):
            reviews.run("job-test")
        job = artifacts.call_args.kwargs
        self.assertEqual(job["status"], "completed")
        self.assertIn(sid, job["result"])
        self.assertIn("--session", self.calls[-1])
        self.assertEqual(len(sessions.list_bindings()), 1)

    def test_native_error_resumes_same_session_with_one_ledger_attempt(self):
        self.native_errors = [("NATIVE_CONNECTION_FAILED", 0)]
        with patch.object(cache, "enabled", return_value=True), \
             patch.object(cache, "lookup", return_value=None) as lookup, \
             patch.object(cache, "store") as store:
            result = self._dispatch(task_id="pi-recovery", timeout_sec=30, allow_cache=True)
        record = sessions.get_task_session("pi-recovery")
        sid = record["session_id"]
        self.assertEqual(result, f"ok:{sid}\n\n[session_id: {sid}]")
        first, second = self.calls
        self.assertEqual(first[first.index("--session-id") + 1], sid)
        self.assertEqual(second[second.index("--session") + 1], record["session_file"])
        self.assertNotIn("--session-id", second)
        self.assertIn("任务", first[-1])
        self.assertEqual(second[-1], dispatch._PI_CONTINUE_PROMPT)
        self.assertEqual(self.timeouts[0], 30)
        self.assertGreater(self.timeouts[1], 0)
        self.assertLess(self.timeouts[1], 30)
        self.assertEqual(record["last_note"], "auto_resume:NATIVE_CONNECTION_FAILED")
        self.assertEqual(record["attempt_count"], 1)
        self.assertEqual(self._binding()["turns"], 1)
        self.assertEqual(budget.summarize()["by_outcome"], {"ok": 1})
        self.assertEqual(budget.summarize()["totals"]["input_tokens"], 80)
        lookup.assert_called_once()
        store.assert_not_called()

    def test_unsupported_native_tool_resumes_same_session_with_dedicated_prompt(self):
        for code in ("UNSUPPORTED_NATIVE_TOOL_REPORT", "UNSUPPORTED_NATIVE_TOOL_EVENT"):
            with self.subTest(code=code):
                self.calls.clear()
                self.native_errors = [(code, 0)]
                task_id = f"pi-recovery-{code.lower()}"
                result = self._dispatch(task_id=task_id, timeout_sec=30, main_session_id=task_id)
                record = sessions.get_task_session(task_id)
                sid = record["session_id"]
                self.assertEqual(result, f"ok:{sid}\n\n[session_id: {sid}]")
                first, second = self.calls
                self.assertEqual(first[first.index("--session-id") + 1], sid)
                self.assertEqual(second[second.index("--session") + 1], record["session_file"])
                self.assertEqual(second[-1], dispatch._PI_NATIVE_TOOL_CONTINUE_PROMPT)
                self.assertEqual(record["status"], "completed")
                self.assertEqual(record["last_note"], f"auto_resume:{code}")

    def test_background_job_reuses_its_attempt_and_only_publishes_final_result(self):
        self.native_errors = [("NATIVE_STREAM_RESET", 1)]
        payload = {"kind": "cli", "request": {
            "member": "xiaolongbao", "prompt": "继续", "task_kind": "research",
            "cwd": str(self.cwd), "task_id": "pi-job-recovery", "terminal": False,
        }}
        attempt_id = budget.begin_dispatch(member="xiaolongbao", team=self.team, task_kind="research")
        with patch.dict(os.environ, {"COWORK_JOB_ATTEMPT_ID": attempt_id}), \
             patch.object(sys, "stdin", StringIO(json.dumps(payload))), \
             patch.object(reviews, "STATE_DIR", self.cwd / "jobs"), \
             patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(dispatch, "_run_command", side_effect=self._fake_run):
            with reviews.database() as db:
                db.execute("INSERT INTO reviews (id, status) VALUES ('pi-job', 'running')")
            reviews.run("pi-job")
            job = reviews.read("pi-job")
        record = sessions.get_task_session("pi-job-recovery")
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["result"], f"ok:{record['session_id']}\n\n[session_id: {record['session_id']}]")
        self.assertEqual(self.calls[1][self.calls[1].index("--session") + 1], record["session_file"])
        self.assertEqual(budget.summarize()["by_outcome"], {"ok": 1})
        self.assertFalse(budget.attempt_is_open(attempt_id))

    def test_native_retry_stops_after_second_failure_on_existing_session(self):
        self._dispatch(task_id="pi-recovery")
        record = sessions.get_task_session("pi-recovery")
        self.calls.clear()
        self.native_errors = [("NATIVE_CONNECTION_FAILED", 0), ("NATIVE_FRAME_REJECTED", 0)]
        result = self._dispatch(task_id="pi-recovery")
        self.assertTrue(result.startswith("[ERROR]"), result)
        self.assertIn("NATIVE_FRAME_REJECTED", result)
        self.assertEqual(len(self.calls), 2)
        for command in self.calls:
            self.assertEqual(command[command.index("--session") + 1], record["session_file"])
        updated = sessions.get_task_session("pi-recovery")
        self.assertEqual(updated["status"], "error")
        self.assertEqual(updated["attempt_count"], 2)
        self.assertEqual(updated["session_id"], record["session_id"])
        self.assertEqual(budget.summarize()["by_outcome"], {"ok": 1, "error": 1})
        self.assertEqual(budget.summarize()["totals"]["input_tokens"], 120)

    def test_pi_auth_error_does_not_resume(self):
        self.native_errors = [("NATIVE_PERMISSION_OR_AUTH", 0)]
        result = self._dispatch(task_id="pi-auth-error")
        self.assertIn("NATIVE_PERMISSION_OR_AUTH", result)
        self.assertEqual(len(self.calls), 1)

    def test_native_error_with_no_saved_task_context_does_not_resume(self):
        self._dispatch(task_id="pi-no-context")
        self.native_errors = [("NATIVE_CONNECTION_FAILED", 1)]

        def lose_current_prompt(command, **kwargs):
            path = Path(command[command.index("--session") + 1])
            original = path.read_bytes()
            result = self._fake_run(command, **kwargs)
            path.write_bytes(original)
            return result

        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(dispatch, "_run_command", side_effect=lose_current_prompt):
            result = dispatch.dispatch_cli(
                "xiaolongbao", "新一轮任务", task_kind="research", task_id="pi-no-context",
                cwd=str(self.cwd), terminal=False,
            )
        self.assertIn("NATIVE_CONNECTION_FAILED", result)
        self.assertEqual(len(self.calls), 2)

    def test_native_error_after_deadline_does_not_resume(self):
        self.native_errors = [("NATIVE_CONNECTION_FAILED", 0)]
        now = 100.0
        fake_run = self._fake_run

        def run_past_deadline(command, **kwargs):
            nonlocal now
            now += 5
            return fake_run(command, **kwargs)

        with patch.object(dispatch.time, "monotonic", side_effect=lambda: now), \
             patch.object(self, "_fake_run", side_effect=run_past_deadline):
            result = self._dispatch(task_id="pi-past-deadline", timeout_sec=5)
        self.assertIn("NATIVE_CONNECTION_FAILED", result)
        self.assertEqual(len(self.calls), 1)

    def test_resume_failure_and_different_id_do_not_retry_or_replace(self):
        self._dispatch(task_id="task-A")
        sid = sessions.get_task_session("task-A")["session_id"]
        for exit_code, response_id, expected in ((1, None, "session not found"), (0, "different-id", "返回不同 session_id")):
            with self.subTest(exit_code=exit_code):
                self.returncode, self.response_id = exit_code, response_id
                before = len(self.calls)
                result = self._dispatch(task_id="task-A", main_session_id="new-main")
                self.assertIn(expected, result)
                self.assertIn("fresh_session=True", result)
                self.assertEqual(len(self.calls), before + 1)
                self.assertEqual(sessions.get_task_session("task-A")["session_id"], sid)

    def test_missing_pi_file_and_native_lock_block_before_launch(self):
        self._dispatch(task_id="task-A")
        entry = sessions.get_task_session("task-A")
        with sessions.dispatch_session_lock("pi", entry["session_id"]):
            result = self._dispatch(task_id="task-A", main_session_id="new-main")
        self.assertIn("正被另一派单占用", result)
        Path(entry["session_file"]).unlink()
        result = self._dispatch(task_id="task-A", main_session_id="new-main")
        self.assertIn("找不到 Pi 会话文件", result)
        self.assertEqual(len(self.calls), 1)

    def test_pi_billing_totals_are_separate_from_latest_context(self):
        messages = [
            {"role": "assistant", "usage": {"input": 20000}},
            {"role": "assistant", "usage": {"input": 20000, "output": 2, "cacheRead": 50, "cacheWrite": 3}},
        ]
        events = [{"type": "message_end", "message": message} for message in messages]
        parsed = sessions.parse_pi_output("\n".join(json.dumps(event) for event in events))
        self.assertEqual(parsed["usage"]["input_tokens"], 40000)
        self.assertEqual(parsed["context_tokens"], 20055)
        self.assertEqual(sessions.pi_context_tokens([{"usage": {"totalTokens": 123}}]), 123)

    def test_invalid_params_are_rejected(self):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(dispatch, "_run_command", side_effect=self._fake_run):
            bad_task = dispatch.dispatch_cli(
                "xiaolongbao", "任务", task_kind="research", cwd=str(self.cwd),
                main_cli="deepseek", main_session_id="session-policy-main",
                task_id="  ",
            )
            bad_flag = dispatch.dispatch_cli(
                "xiaolongbao", "任务", task_kind="research", cwd=str(self.cwd),
                main_cli="deepseek", main_session_id="session-policy-main",
                fresh_session="yes",
            )
        self.assertIn("[ERROR]", bad_task)
        self.assertIn("task_id", bad_task)
        self.assertIn("[ERROR]", bad_flag)
        self.assertIn("fresh_session", bad_flag)

    def test_xiaolongbao_requires_task_id_and_legacy_binding_rebuilds(self):
        missing = self._dispatch()
        self.assertIn("[ERROR]", missing)
        self.assertIn("task_id", missing)
        first = self._dispatch(task_id="task-A")
        sid1 = self._binding()["session_id"]
        self.assertIn(sid1, first)
        sessions.delete_task_session("task-A")
        self._rewrite_binding(lambda record: record.update(last_task_id=None))
        second = self._dispatch(task_id="task-A")
        sid2 = self._binding()["session_id"]
        self.assertNotEqual(sid2, sid1)
        self.assertIn(sid2, second)
        self.assertIn("task_id_changed:unset->task-A", self._binding()["last_rebuilt_reason"])

    def test_novel_writing_resumes_large_context(self):
        self.usage = {"input": 150_000, "output": 20}
        self._dispatch(task_kind="novel_writing", task_id="task-novel")
        sid = self._binding()["session_id"]
        self.assertEqual(sessions.get_task_session("task-novel")["context_tokens"], 150_020)

        result = self._dispatch(task_kind="novel_writing", task_id="task-novel")
        self.assertIn(f"ok:{sid}", result)
        self.assertEqual(self._binding()["session_id"], sid)
        self.assertEqual(sessions.get_task_session("task-novel")["effort"], "medium")
        self.assertIsNone(self._binding().get("last_rebuilt_reason"))

    def test_context_estimate_helpers(self):
        self.assertEqual(sessions.estimate_context_tokens({"input": 500, "cacheRead": 100}), 500)
        self.assertEqual(sessions.estimate_context_tokens({"input": 500, "cacheRead": 600}), 1100)
        self.assertEqual(sessions.estimate_context_tokens({"input_tokens": 50, "cache_read_input_tokens": 60}), 110)
        self.assertEqual(sessions.estimate_context_tokens({"totalTokens": 999}), 999)
        self.assertEqual(sessions.estimate_context_tokens(None), 0)
        self.assertEqual(sessions.normalize_task_id("  task-x "), "task-x")
        for bad in ("", "  ", 42):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sessions.normalize_task_id(bad)

    def test_mcp_forwards_session_policy_params(self):
        try:
            mcp_server = importlib.import_module("cowork.mcp_server")
        except ImportError as exc:
            self.fail(f"mcp server unavailable: {exc}")
        with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_cli(
                "claude", "task", fresh_session=True, task_id="task-z",
            ))
        self.assertIs(call.call_args.kwargs["fresh_session"], True)
        self.assertEqual(call.call_args.kwargs["task_id"], "task-z")
        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_cli_job(
                "claude", "task", fresh_session=True, task_id="task-z",
            ))
        self.assertIs(call.call_args.kwargs["fresh_session"], True)
        self.assertEqual(call.call_args.kwargs["task_id"], "task-z")
        with patch.object(mcp_server._reviews, "start", return_value={"review_id": "r"}) as call:
            asyncio.run(mcp_server.start_codex_review(
                "task", fresh_session=True, task_id="task-z",
            ))
        self.assertIs(call.call_args.kwargs["fresh_session"], True)
        self.assertEqual(call.call_args.kwargs["task_id"], "task-z")


if __name__ == "__main__":
    unittest.main()
