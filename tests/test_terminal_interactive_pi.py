import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, config, dispatch, sessions, terminal
from tests._helpers import patch_unpaused_team


class InteractivePiTerminalTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _session_file(self, session_id: str, text: str = "INTERACTIVE_RESULT") -> Path:
        folder = self.root / "sessions" / "--test--"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"2026-12-19T00-00-00-000Z_{session_id}.jsonl"
        rows = [
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "第一行任务 第二行任务"}]}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                    "usage": {"input": 120, "output": 8, "cacheRead": 20, "totalTokens": 148},
                },
            },
        ]
        path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
        return path

    def test_dispatch_xiaolongbao_terminal_opens_locks_sends_and_reads(self):
        team = config.load_team()
        team["pm"] = "codex"
        team["dispatch_prompts"]["member_prefixes"] = {}
        holder: dict[str, str] = {}

        def fake_wait(session_id, timeout=10.0, root=None):
            holder["session_id"] = session_id
            return self._session_file(session_id)

        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(terminal, "open_new_terminal", return_value={
                 "macos_window_id": "555",
                 "tty": "/dev/ttys099",
                 "term_session_id": "TERM-UUID-1",
             }) as opened, \
             patch.object(terminal, "read_terminal_contents", return_value="pi ❯"), \
             patch.object(terminal, "send_terminal_input") as sent, \
             patch.object(terminal, "submit_terminal_input"), \
             patch.object(terminal, "wait_pi_session_file", side_effect=fake_wait):
            result = dispatch.dispatch_cli(
                "xiaolongbao",
                "第一行任务\n第二行任务",
                reviewer="deepseek",
                task_kind="research",
                task_id="task-pi-visual",
                terminal=True,
                timeout_sec=10,
            )
        session_id = holder.get("session_id")
        self.assertTrue(session_id)
        self.assertEqual(result, f"INTERACTIVE_RESULT\n\n[session_id: {session_id}]")
        opened.assert_called_once()
        self.assertIn("--session-id", opened.call_args.args[0])
        self.assertIn("--provider gemini-app", opened.call_args.args[0])
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[0], "555")
        self.assertIn("第一行任务\n第二行任务", sent.call_args.args[1])
        rows = terminal.list_terminals()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "released")
        self.assertEqual(rows[0]["member"], "xiaolongbao")
        self.assertEqual(rows[0]["macos_window_id"], "555")
        self.assertEqual(rows[0]["term_session_id"], "TERM-UUID-1")
        self.assertEqual(rows[0]["pi_session_id"], session_id)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["totals"]["input_tokens"], 120)
        self.assertEqual(summary["totals"]["output_tokens"], 8)

    def test_native_error_recovery_uses_same_terminal_and_stops_after_one_retry(self):
        team = config.load_team()
        team["pm"] = "codex"
        cases = (
            ("NATIVE_CONNECTION_FAILED", dispatch._PI_CONTINUE_PROMPT, False),
            ("NATIVE_CONNECTION_FAILED", dispatch._PI_CONTINUE_PROMPT, True),
            ("UNSUPPORTED_NATIVE_TOOL_REPORT", dispatch._PI_NATIVE_TOOL_CONTINUE_PROMPT, False),
        )
        for code, expected_prompt, final_error in cases:
            with self.subTest(code=code, final_error=final_error):
                first_error = {
                    "role": "assistant", "content": [{"type": "text", "text": "PARTIAL"}],
                    "stopReason": "error", "errorMessage": f"Native response failed verification: [{code}]",
                    "usage": {"input": 40, "output": 2},
                }
                task_id = f"task-pi-recover-{code.lower()}-{final_error}"
                holder = {}

                def append_messages(path, *messages):
                    with path.open("a", encoding="utf-8") as stream:
                        for message in messages:
                            stream.write(json.dumps({"type": "message", "message": message}) + "\n")

                def fake_wait(session_id, **kwargs):
                    path = self.root / f"test_{session_id}.jsonl"
                    holder["path"] = path
                    holder["session_id"] = session_id
                    append_messages(path, {"role": "user", "content": "任务"}, first_error)
                    return path

                def fake_send(window_id, prompt):
                    if prompt == expected_prompt:
                        final = first_error if final_error else {
                            "role": "assistant", "content": [{"type": "text", "text": "RECOVERED"}],
                            "usage": {"input": 60, "output": 3},
                        }
                        append_messages(holder["path"], {"role": "user", "content": prompt}, final)

                with patch.object(dispatch, "load_team", return_value=team), \
                     patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
                     patch.object(terminal, "open_new_terminal", return_value={
                         "macos_window_id": "558", "term_session_id": "RECOVERY-TERM",
                     }) as opened, \
                     patch.object(terminal, "read_terminal_contents", return_value="pi ❯"), \
                     patch.object(terminal, "send_terminal_input", side_effect=fake_send) as sent, \
                     patch.object(terminal, "wait_pi_session_file", side_effect=fake_wait), \
                     patch.object(terminal, "close_terminal_window") as closed:
                    result = dispatch.dispatch_cli(
                        "xiaolongbao", "任务", reviewer="deepseek", task_kind="research", task_id=task_id,
                        terminal=True, timeout_sec=10, skip_standard_prompt=True,
                    )
                opened.assert_called_once()
                self.assertEqual([call.args for call in sent.call_args_list], [
                    ("558", "任务"), ("558", expected_prompt),
                ])
                record = sessions.get_task_session(task_id)
                self.assertEqual(record["session_id"], holder["session_id"])
                self.assertIn(f"[session_id: {record['session_id']}]", result)
                self.assertEqual(record["attempt_count"], 1)
                self.assertEqual(record["last_note"], f"auto_resume:{code}")
                self.assertNotIn("PARTIAL", result)
                if final_error:
                    self.assertTrue(result.startswith("[ERROR]"), result)
                    self.assertIn(code, result)
                    self.assertEqual(record["status"], "error")
                    closed.assert_called_once()
                else:
                    self.assertTrue(result.startswith("RECOVERED"), result)
                    self.assertEqual(record["status"], "completed")
                    closed.assert_not_called()
        self.assertEqual(budget.summarize()["by_outcome"], {"ok": 2, "error": 1})
        self.assertEqual(budget.summarize()["totals"]["input_tokens"], 280)

    def test_interactive_terminal_timeout_releases_lock(self):
        team = config.load_team()
        team["pm"] = "codex"
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(terminal, "open_new_terminal", return_value={
                 "macos_window_id": "556", "tty": "/dev/ttys098", "term_session_id": "TERM-UUID-2",
             }), \
             patch.object(terminal, "read_terminal_contents", return_value="pi ❯"), \
             patch.object(terminal, "send_terminal_input"), \
             patch.object(terminal, "submit_terminal_input"), \
             patch.object(terminal, "wait_pi_session_file", return_value=None):
            result = dispatch.dispatch_cli(
                "xiaolongbao", "任务", reviewer="deepseek", task_kind="research",
                task_id="task-pi-timeout",
                terminal=True, timeout_sec=1,
            )
        self.assertIn("[ERROR]", result)
        self.assertIn("执行超时", result)
        self.assertIn("[session_id:", result)
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["status"], "released")
        self.assertEqual(budget.summarize()["totals"]["calls"], 1)
        self.assertEqual(budget.summarize()["by_outcome"]["timeout"], 1)

    def test_interactive_terminal_finishes_past_former_dispatch_limits(self):
        team = config.load_team()
        team["pm"] = "codex"
        team["dispatch_prompts"]["member_prefixes"] = {}
        session_file = self.root / "long-turn.jsonl"
        rows = [
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "任务"}]}},
        ]
        for index in range(16):
            rows.append({
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "id": f"c{index}", "name": "read", "arguments": {}}],
                    "usage": {"input": 10_000, "output": 5},
                },
            })
        session_file.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )
        now = 1000.0

        def advance_clock(seconds):
            nonlocal now
            if seconds != 0.25:
                now += seconds
                return
            self.assertLess(now, 1600.0, "terminal polled again after the final reply")
            now += 601
            final_reply = {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "FINAL_REPLY"}],
                    "usage": {"input": 100, "output": 8},
                },
            }
            with session_file.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(final_reply) + "\n")

        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(terminal, "open_new_terminal", return_value={
                 "macos_window_id": "557", "tty": "/dev/ttys097", "term_session_id": "LONG-TERM-1",
             }), \
             patch.object(terminal, "read_terminal_contents", return_value="pi ❯"), \
             patch.object(terminal, "send_terminal_input"), \
             patch.object(terminal, "submit_terminal_input"), \
             patch.object(terminal, "wait_pi_session_file", return_value=session_file), \
             patch.object(terminal, "close_terminal_window") as closed, \
             patch.object(dispatch.time, "monotonic", side_effect=lambda: now), \
             patch.object(dispatch.time, "sleep", side_effect=advance_clock):
            result = dispatch.dispatch_cli(
                "xiaolongbao", "任务", reviewer="deepseek", task_kind="research",
                task_id="task-pi-long-turn", terminal=True,
            )
        record = sessions.get_task_session("task-pi-long-turn")
        self.assertIsNotNone(record, result)
        self.assertEqual(result, f"FINAL_REPLY\n\n[session_id: {record['session_id']}]")
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["context_tokens"], 108)
        self.assertEqual(terminal.list_terminals()[0]["status"], "released")
        closed.assert_not_called()
        summary = budget.summarize()
        self.assertEqual(summary["by_outcome"], {"ok": 1})
        self.assertEqual(summary["totals"]["output_tokens"], 88)
        self.assertEqual(summary["totals"]["input_tokens"], 160_100)

    def test_open_terminal_primitives_and_session_file_wait(self):
        calls = []

        def fake_osascript(script, timeout=8.0):
            calls.append(script)
            if "get id of windows" in script:
                return "10, 11" if len([c for c in calls if "get id of windows" in c]) == 1 else "10, 11, 12"
            if "get tty" in script:
                return "/dev/ttys077"
            if "get contents" in script:
                return "screen-content"
            return ""

        with patch.object(terminal, "_osascript", side_effect=fake_osascript), \
             patch.object(terminal, "_term_session_id_for_tty", return_value="TERM-77"):
            fields = terminal.open_new_terminal('cd /tmp && exec pi')
        self.assertEqual(fields, {"macos_window_id": "12", "tty": "/dev/ttys077", "term_session_id": "TERM-77"})
        self.assertTrue(any('do script "cd /tmp && exec pi"' in call for call in calls))

        with patch.object(terminal, "_osascript", return_value="") as osa:
            terminal.send_terminal_input("12", 'say "hi"')
        self.assertIn('in (selected tab of window id 12)', osa.call_args.args[0])
        self.assertIn('say \\"hi\\"', osa.call_args.args[0])

        with patch.object(terminal, "_osascript", return_value="hello"):
            self.assertEqual(terminal.read_terminal_contents("12"), "hello")

        session_id = "12345678-1234-1234-1234-123456789abc"
        path = self._session_file(session_id)
        found = terminal.wait_pi_session_file(session_id, timeout=1.0, root=self.root / "sessions")
        self.assertEqual(found, path)
        self.assertIsNone(terminal.wait_pi_session_file("bad/id", timeout=0.1, root=self.root / "sessions"))


if __name__ == "__main__":
    unittest.main()
