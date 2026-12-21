import json
import inspect
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config, dispatch, terminal
from tests._helpers import patch_unpaused_team


class InteractiveAllProtocolsTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.team = config.load_team()
        self.team["pm"] = "codex"
        self.cwd = str(self.root)

    def _common_patches(self, open_side_effect, screen="❯"):
        return [
            patch.object(Path, "home", return_value=self.home),
            patch.object(dispatch, "load_team", return_value=self.team),
            patch.object(dispatch, "resolve_bin", return_value="/fake/bin"),
            patch.object(terminal, "open_new_terminal", side_effect=open_side_effect),
            patch.object(terminal, "read_terminal_contents", return_value=screen),
            patch.object(terminal, "send_terminal_input"),
            patch.object(terminal, "submit_terminal_input"),
        ]

    def test_deepseek_dispatch_interactive_injects_and_reads_session(self):
        def open_terminal(command):
            folder = self.home / ".deepseek" / "sessions" / "--test--" / "deepseek-session-1"
            folder.mkdir(parents=True)
            events = [
                {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "第一行任务 第二行任务"}]}},
                {"type": "assistant/message", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "DeepSeek_INTERACTIVE_RESULT"}]}}},
                {"type": "turn/end", "data": {"reason": {"kind": "completed"}}},
            ]
            text = "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n"
            compressed = subprocess.run(["zstd", "-q", "-c"], input=text.encode(), capture_output=True, check=True).stdout
            (folder / "session.v4.jsonl.zstd").write_bytes(compressed)
            return {"macos_window_id": "610", "tty": "/dev/ttys010", "term_session_id": "DeepSeek-TERM-1"}

        patches = self._common_patches(open_terminal, screen="说点什么")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        result = dispatch.dispatch_deepseek(
            "第一行任务\n第二行任务", task_kind="research", effort="low",
            cwd=self.cwd, terminal=True, timeout_sec=5,
        )
        self.assertEqual(result, "DeepSeek_INTERACTIVE_RESULT\n\n[session_id: deepseek-session-1]")
        terminal.submit_terminal_input.assert_called_once_with("610")
        self.assertIn("第一行任务\n第二行任务", terminal.send_terminal_input.call_args.args[1])
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["protocol"], "deepseek")
        self.assertEqual(rows[0]["status"], "released")
        self.assertEqual(rows[0]["session_id"], "deepseek-session-1")

    def test_deepseek_ignores_box_border_and_aborts_when_unaccepted(self):
        screens = iter([
            "╭── booting ──╮",
            "说点什么\n● 正在启动 DeepSeek…",
            "说点什么\n完全访问",
            "说点什么\n完全访问",
        ])
        def next_screen(_wid):
            return next(screens, "说点什么\n完全访问")

        def open_terminal(_command):
            return {"macos_window_id": "619", "tty": "/dev/ttys019", "term_session_id": "DeepSeek-TERM-HANG"}

        patches = self._common_patches(open_terminal, screen="说点什么")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with patch.object(terminal, "read_terminal_contents", side_effect=next_screen), \
             patch.object(terminal, "close_terminal_window") as close_win, \
             patch.object(dispatch.time, "sleep"):
            result = dispatch.dispatch_deepseek(
                "第一行任务\n第二行任务", task_kind="research", effort="low",
                cwd=self.cwd, terminal=True, timeout_sec=5,
            )
        self.assertIn("DeepSeek 交互终端未受理输入", result)
        self.assertEqual(terminal.submit_terminal_input.call_count, 3)
        close_win.assert_called_once()

    def test_claude_dispatch_interactive_reads_transcript(self):
        def open_terminal(command):
            session_id = command.split("--session-id ")[1].split()[0]
            folder = self.home / ".claude" / "projects" / "-test-"
            folder.mkdir(parents=True)
            rows = [
                {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "任务测试"}]}},
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "CLAUDE_INTERACTIVE_RESULT"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 80, "output_tokens": 6, "cache_read_input_tokens": 10},
                    },
                },
            ]
            (folder / f"{session_id}.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8"
            )
            return {"macos_window_id": "611", "tty": "/dev/ttys011", "term_session_id": "CLAUDE-TERM-1"}

        patches = self._common_patches(open_terminal, screen="Claude ❯")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        result = dispatch.dispatch_cli(
            "claude", "任务测试", reviewer="deepseek", task_kind="code",
            cwd=self.cwd, terminal=True, timeout_sec=5,
        )
        self.assertTrue(result.startswith("CLAUDE_INTERACTIVE_RESULT\n\n[session_id: "))
        command = terminal.open_new_terminal.call_args.args[0]
        self.assertIn("--model gpt-5", command)
        self.assertIn("--effort medium", command)
        self.assertIn("--session-id", command)
        terminal.submit_terminal_input.assert_called_once_with("611")
        self.assertEqual(terminal.list_terminals()[0]["protocol"], "claude")
        self.assertEqual(terminal.list_terminals()[0]["status"], "released")

    def test_codex_dispatch_interactive_reads_rollout(self):
        self.team["pm"] = "claude"
        def open_terminal(command):
            folder = self.home / ".codex" / "sessions" / "2026" / "12" / "19"
            folder.mkdir(parents=True)
            events = [
                {"type": "session_meta", "payload": {"session_id": "codex-thread-1"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "任务测试"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CODEX_INTERACTIVE_RESULT"}]}},
                {"type": "event_msg", "payload": {"type": "task_complete", "error": None, "last_agent_message": "CODEX_INTERACTIVE_RESULT"}},
            ]
            (folder / "rollout-2026-12-19T00-00-00-codex-thread-1.jsonl").write_text(
                "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8"
            )
            return {"macos_window_id": "612", "tty": "/dev/ttys012", "term_session_id": "CODEX-TERM-1"}

        patches = self._common_patches(open_terminal, screen="Codex ›")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        result = dispatch.dispatch_cli(
            "codex_ro", "任务测试", task_kind="research",
            cwd=self.cwd, terminal=True, timeout_sec=5,
        )
        self.assertEqual(result, "CODEX_INTERACTIVE_RESULT\n\n[session_id: codex-thread-1]")
        command = terminal.open_new_terminal.call_args.args[0]
        self.assertIn("-m gpt-5", command)
        self.assertIn('model_reasoning_effort="medium"', command)
        terminal.submit_terminal_input.assert_called_once_with("612")
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["protocol"], "codex")
        self.assertEqual(rows[0]["status"], "released")

    def _dispatch_staged_codex_rollout(self, assistant_texts, completion=None):
        self.team["pm"] = "claude"
        rollout = self.home / ".codex" / "sessions" / "rollout-staged.jsonl"
        now = 1000.0

        def open_terminal(command):
            rollout.parent.mkdir(parents=True)
            events = [
                {"type": "session_meta", "payload": {"id": "codex-staged"}},
                {"type": "event_msg", "payload": {
                    "type": "task_complete", "last_agent_message": "上一轮结果",
                }},
                {"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": "任务测试",
                }},
            ]
            events.extend(
                {"type": "response_item", "payload": {
                    "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }}
                for text in assistant_texts
            )
            rollout.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
            return {"macos_window_id": "613", "tty": "/dev/ttys013", "term_session_id": "CODEX-STAGED"}

        def advance_clock(seconds):
            nonlocal now, completion
            now += seconds
            if seconds == 0.25 and completion is not None:
                event = {"type": "event_msg", "payload": {"type": "task_complete", **completion}}
                with rollout.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event) + "\n")
                completion = None

        for mock in self._common_patches(open_terminal, screen="Codex ›"):
            mock.start()
            self.addCleanup(mock.stop)
        with patch.object(dispatch.time, "monotonic", side_effect=lambda: now), \
             patch.object(dispatch.time, "sleep", side_effect=advance_clock), \
             patch.object(terminal, "close_terminal_window"):
            return dispatch.dispatch_cli(
                "codex_ro", "任务测试", task_kind="research",
                cwd=self.cwd, terminal=True, timeout_sec=1,
            )

    def test_codex_dispatch_interactive_waits_for_task_complete(self):
        result = self._dispatch_staged_codex_rollout(
            ["正在检查"], {"last_agent_message": "最终结果"},
        )
        self.assertEqual(result, "最终结果\n\n[session_id: codex-staged]")

    def test_codex_dispatch_interactive_falls_back_to_latest_assistant_message(self):
        result = self._dispatch_staged_codex_rollout(["正在检查", "最新答复"], {})
        self.assertEqual(result, "最新答复\n\n[session_id: codex-staged]")

    def test_codex_dispatch_interactive_reports_task_complete_error(self):
        result = self._dispatch_staged_codex_rollout(
            ["正在检查"], {"error": {"message": "任务失败"}, "last_agent_message": "部分结果"},
        )
        self.assertEqual(result, "[ERROR] codex_ro 执行失败: 任务失败\n[session_id: codex-staged]")

    def test_codex_dispatch_interactive_completes_without_text(self):
        result = self._dispatch_staged_codex_rollout([], {})
        self.assertEqual(result, "\n\n[session_id: codex-staged]")

    def test_codex_dispatch_interactive_times_out_after_progress(self):
        result = self._dispatch_staged_codex_rollout(["正在检查"])
        self.assertEqual(result, "[ERROR] codex_ro 执行超时（>1s）\n[session_id: codex-staged]")

    def test_agy_terminal_dispatches_via_interactive(self):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/agy"), \
             patch.object(dispatch, "_dispatch_interactive_terminal", return_value="AGY_INTERACTIVE") as interactive:
            result = dispatch.dispatch_cli(
                "antigravity", "任务", task_kind="research", cwd=self.cwd,
                terminal=True,
            )
        self.assertEqual(result, "AGY_INTERACTIVE")
        interactive.assert_called_once()
        self.assertEqual(interactive.call_args.kwargs["protocol"], "agy")

    def test_interactive_command_builders(self):
        pi_cmd = dispatch._interactive_command(
            "pi", executable=None, meta={"model": "gemini-pro", "effective_effort": "low"},
            cwd="/tmp", session_id="uuid-1",
        )
        self.assertIn("--provider gemini-app --model gemini-pro --thinking low", pi_cmd)
        self.assertIn("--session-id uuid-1", pi_cmd)
        deepseek_cmd = dispatch._interactive_command(
            "deepseek", executable="/fake/ds", meta={"model": "deepseek-reasoner"},
            cwd="/tmp", session_id="uuid-2",
        )
        self.assertIn("/fake/ds", deepseek_cmd)
        self.assertNotIn("uuid-2", deepseek_cmd)
        claude_cmd = dispatch._interactive_command(
            "claude", executable="/fake/claude", meta={"model": "gpt-5", "effective_effort": "medium"},
            cwd="/tmp", session_id="uuid-3",
        )
        self.assertIn("--model gpt-5 --effort medium --session-id uuid-3", claude_cmd)
        codex_cmd = dispatch._interactive_command(
            "codex", executable="/fake/codex", meta={"model": "gpt-5", "effective_effort": "high"},
            cwd="/tmp", session_id="uuid-4",
        )
        self.assertIn("-m gpt-5", codex_cmd)
        self.assertIn('model_reasoning_effort="high"', codex_cmd)
        agy_cmd = dispatch._interactive_command(
            "agy", executable="/fake/agy", meta={"model": "gemini-2.5-flash-lite", "effective_effort": "low"},
            cwd="/tmp", session_id="uuid-5",
        )
        self.assertIn("/fake/agy --mode auto --model gemini-2.5-flash-lite --effort low", agy_cmd)

    def test_agy_dispatch_interactive_extracts_reply(self):
        screens = iter([
            "Antigravity CLI 1.6.1\n? for shortcuts",
            "> 仅回复 AGY_OK\n⣾ Generating...\nesc to cancel",
            "────────────────────────────────────────\n> 仅回复 AGY_OK\n\n  AGY_OK\n\n────────────────────────────────────────\n? for shortcuts",
        ])
        def next_screen(_wid):
            return next(screens, "────────────────────────────────────────\n> 仅回复 AGY_OK\n\n  AGY_OK\n\n────────────────────────────────────────\n? for shortcuts")

        def open_terminal(_command):
            return {"macos_window_id": "620", "tty": "/dev/ttys020", "term_session_id": "AGY-TERM-1"}

        patches = self._common_patches(open_terminal, screen="? for shortcuts")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with patch.object(terminal, "read_terminal_contents", side_effect=next_screen), \
             patch.object(dispatch.time, "sleep"):
            result = dispatch._dispatch_interactive_terminal(
                "antigravity",
                "仅回复 AGY_OK",
                protocol="agy",
                executable="/fake/agy",
                cwd=self.cwd,
                timeout_sec=5,
                team=self.team,
                meta={"model": "gemini-2.5-flash-lite", "effective_effort": "low"},
                task_kind="research",
                task_profile=None,
                worker_member="antigravity",
            )
        self.assertTrue(result.startswith("AGY_OK\n\n[session_id: "))
        terminal.submit_terminal_input.assert_called_once_with("620")

    def test_dispatch_defaults_to_visible_terminal(self):
        self.assertIs(inspect.signature(dispatch.dispatch_cli).parameters["terminal"].default, True)
        self.assertIs(inspect.signature(dispatch.dispatch_deepseek).parameters["terminal"].default, True)
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
             patch.object(dispatch, "_dispatch_interactive_terminal", return_value="INTERACTIVE") as interactive:
            self.assertEqual(
                dispatch.dispatch_cli(
                    "claude", "task", reviewer="deepseek", task_kind="code", cwd=self.cwd
                ),
                "INTERACTIVE",
            )
            self.assertEqual(
                dispatch.dispatch_deepseek("task", task_kind="research", cwd=self.cwd),
                "INTERACTIVE",
            )
        self.assertEqual(interactive.call_count, 2)
        final_event = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "headless"})
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch, "_dispatch_interactive_terminal") as interactive, \
             patch.object(dispatch.subprocess, "run", side_effect=[
                 subprocess.CompletedProcess([], 0, stdout="headless", stderr=""),
                 subprocess.CompletedProcess([], 0, stdout=final_event, stderr=""),
             ]):
            self.assertEqual(
                dispatch.dispatch_cli(
                    "claude", "task", reviewer="deepseek", task_kind="code", cwd=self.cwd, terminal=False
                ),
                "headless",
            )
            self.assertEqual(
                dispatch.dispatch_deepseek("task", task_kind="research", cwd=self.cwd, terminal=False),
                "headless",
            )
        interactive.assert_not_called()


if __name__ == "__main__":
    unittest.main()
