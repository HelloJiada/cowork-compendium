"""Tests for phase 2A real-time monitor, streaming dispatch, and native resume."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, cli, dispatch, monitor, sessions
from tests._helpers import patch_unpaused_team


class StreamSummaryTests(unittest.TestCase):
    def test_five_protocols_parse_summary_and_session(self):
        cases = [
            (
                "codex",
                json.dumps({"type": "thread.started", "thread_id": "codex-session-1"}),
                None,
                "codex-session-1",
            ),
            (
                "codex",
                json.dumps({"type": "item.completed", "item": {
                    "type": "agent_message", "text": "CODEX_DONE_LINE",
                }}),
                "CODEX_DONE_LINE",
                None,
            ),
            (
                "deepseek",
                json.dumps({"type": "session", "sessionId": "deepseek-session-1"}),
                None,
                "deepseek-session-1",
            ),
            (
                "deepseek",
                json.dumps({
                    "type": "final", "sessionId": "deepseek-session-1",
                    "reason": {"kind": "completed"}, "text": "DEEPSEEK_DONE_LINE",
                }),
                "DEEPSEEK_DONE_LINE",
                "deepseek-session-1",
            ),
            (
                "pi",
                json.dumps({"type": "session", "version": 3, "id": "pi-session-1"}),
                None,
                "pi-session-1",
            ),
            (
                "pi",
                json.dumps({"type": "message_end", "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "PI_DONE_LINE"}],
                    "usage": {"input": 10, "output": 2},
                }}),
                "PI_DONE_LINE",
                None,
            ),
            (
                "claude",
                json.dumps({
                    "type": "assistant", "session_id": "claude-session-1",
                    "message": {"content": [{"type": "text", "text": "CLAUDE_DONE_LINE"}]},
                }),
                "CLAUDE_DONE_LINE",
                "claude-session-1",
            ),
            (
                "agy",
                json.dumps({
                    "conversation_id": "agy-session-1",
                    "response": "AGY_DONE_LINE",
                }),
                "AGY_DONE_LINE",
                "agy-session-1",
            ),
        ]
        for protocol, line, expected_summary, expected_session in cases:
            with self.subTest(protocol=protocol, line=line[:80]):
                summary, session_id = monitor.summarize_stream_line(protocol, line)
                self.assertEqual(session_id, expected_session)
                if expected_summary is None:
                    self.assertIsNotNone(summary)
                else:
                    self.assertIn(expected_summary, summary or "")
                if summary is not None:
                    self.assertLessEqual(len(summary), 160)
                    self.assertNotIn("\n", summary)

    def test_invalid_lines_never_raise_and_summary_is_bounded(self):
        for protocol, line in (
            ("codex", "not-json"),
            ("deepseek", "[]"),
            ("pi", "{broken"),
            ("claude", '{"type": "unknown"}'),
            ("agy", ""),
            ("unknown", "plain text"),
        ):
            with self.subTest(protocol=protocol, line=line):
                summary, session_id = monitor.summarize_stream_line(protocol, line)
                self.assertIsNone(session_id)
                if protocol == "claude":
                    self.assertIsNotNone(summary)
                elif line in ("", "not-json", "[]", "{broken", "plain text"):
                    self.assertIsNone(summary)
        long_text = ("line one\nline two " * 30).strip()
        summary, _ = monitor.summarize_stream_line(
            "claude", json.dumps({"type": "result", "result": long_text}),
        )
        self.assertIsNotNone(summary)
        self.assertLessEqual(len(summary), 160)
        self.assertNotIn("\n", summary)


class StreamingCommandTests(unittest.TestCase):
    def test_real_subprocess_streams_lines_in_realtime(self):
        script = (
            "import sys, time\n"
            "print('first-line', flush=True)\n"
            "time.sleep(0.05)\n"
            "print('second-line', flush=True)\n"
        )
        seen: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            res = dispatch._run_command(
                [sys.executable, "-u", "-c", script],
                cwd=tmp,
                env=os.environ.copy(),
                timeout_sec=5,
                on_stdout_line=seen.append,
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(seen, ["first-line", "second-line"])
        self.assertIn("first-line\n", res.stdout)
        self.assertIn("second-line", res.stdout)

    def test_real_subprocess_timeout_cleans_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            child_code = "import time; time.sleep(30)"
            shell = (
                f"{shlex.quote(sys.executable)} -c {shlex.quote(child_code)} & "
                f"echo $! > {shlex.quote(str(pid_file))}; wait"
            )
            seen: list[str] = []
            with self.assertRaises(subprocess.TimeoutExpired):
                dispatch._run_command(
                    ["/bin/sh", "-c", shell],
                    cwd=tmp,
                    env=os.environ.copy(),
                    timeout_sec=1,
                    on_stdout_line=seen.append,
                )
            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text().strip())
            deadline = time.time() + 3
            alive = True
            while time.time() < deadline:
                try:
                    probe = subprocess.run(
                        ["ps", "-p", str(child_pid), "-o", "stat="],
                        capture_output=True,
                        text=True,
                    )
                    state = probe.stdout.strip()
                    alive = bool(state) and not state.startswith("Z")
                except PermissionError:
                    alive = monitor._pid_alive(child_pid)
                if not alive:
                    break
                time.sleep(0.05)
            self.assertFalse(alive, f"child process {child_pid} survived timeout")

    def test_timeout_kills_sigterm_ignoring_child_without_waiting(self):
        seen: list[str] = []
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(subprocess.TimeoutExpired):
                dispatch._run_command(
                    ["/bin/sh", "-c", '(trap "" TERM; sleep 2; echo survived) & wait'],
                    cwd=tmp,
                    env={},
                    timeout_sec=0.3,
                    on_stdout_line=seen.append,
                )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assertNotIn("survived", "".join(seen))


class MonitorStateTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.monitor_dir = monitor._monitor_dir()

    def test_record_list_format_and_resume_command(self):
        started = monitor.record_run_start(
            "attempt-1",
            task_id="task-1",
            member="codex_ro",
            worker="codex",
            role="reviewer",
            model="gpt-5",
            effort="low",
            mode="read-only",
            cwd="/tmp/project",
            session_id="session-1",
        )
        self.assertEqual(started["status"], "running")
        monitor.record_run_progress("attempt-1", summary="thinking about code")
        monitor.record_run_progress("attempt-1", summary="thinking about code")
        monitor.record_run_progress(
            "attempt-1", summary="found ONE issue", session_id="session-2",
        )
        live_lines = (self.monitor_dir / "live.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            sum(1 for line in live_lines if "thinking about code" in line), 1,
        )
        ended = monitor.record_run_end(
            "attempt-1",
            outcome="ok",
            duration_ms=1234.5,
            session_id="session-2",
            usage={"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 12},
        )
        self.assertEqual(ended["status"], "completed")
        rows = monitor.list_runs()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["member"], "codex_ro")
        self.assertEqual(row["task_id"], "task-1")
        self.assertEqual(row["last_event"], "found ONE issue")
        self.assertEqual(row["session_id"], "session-2")
        self.assertEqual(row["usage"]["input_tokens"], 100)
        self.assertEqual(
            row["resume_command"],
            "python3 -B manage.py resume --task-id task-1 --member codex_ro",
        )
        text = monitor.format_runs(rows)
        self.assertIn("codex_ro", text)
        self.assertIn("task-1", text)
        self.assertIn("cache 80.0%", text)
        self.assertIn("resume: python3 -B manage.py resume", text)
        self.assertEqual(monitor.format_runs([]), "(no runs)")
        events = [
            json.loads(line)
            for line in (self.monitor_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([event["event"] for event in events], [
            "start", "progress", "progress", "end",
        ])

    def test_pid_liveness_and_active_filter(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=5)
        monitor.record_run_start(
            "alive-run", task_id="t1", member="codex_ro", pid=os.getpid(),
        )
        monitor.record_run_start(
            "dead-run", task_id="t2", member="codex_ro", pid=dead.pid,
        )
        rows = monitor.list_runs()
        by_id = {row["attempt_id"]: row for row in rows}
        self.assertTrue(by_id["alive-run"]["pid_alive"])
        self.assertFalse(by_id["dead-run"]["pid_alive"])
        active = monitor.list_runs(active_only=True)
        self.assertEqual([row["attempt_id"] for row in active], ["alive-run"])
        with self.assertRaises(ValueError):
            monitor.list_runs(limit=0)

    def test_pid_alive_does_not_reap_child_exit_code(self):
        proc = subprocess.Popen(["/bin/sh", "-c", "exit 7"])
        try:
            time.sleep(0.1)
            zombie_probe = subprocess.CompletedProcess(["ps"], 0, "Z\n", "")
            with patch.object(monitor.shutil, "which", return_value="/bin/ps"), \
                 patch.object(monitor.subprocess, "run", return_value=zombie_probe):
                self.assertFalse(monitor._pid_alive(proc.pid))
            self.assertEqual(proc.wait(timeout=3), 7)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)

    def test_usage_numbers_aligns_with_budget_normalize_for_net_input(self):
        usage = {"inputTokens": 10, "cacheReadTokens": 80, "outputTokens": 5}
        normalized = budget._normalize_usage(usage)
        expected = (
            normalized.get("input_tokens", 0),
            normalized.get("cached_input_tokens", 0),
            normalized.get("output_tokens", 0),
        )
        self.assertEqual(expected, (90, 80, 5))
        self.assertEqual(monitor._usage_numbers(usage), expected)
        text = monitor.format_runs([{
            "status": "completed",
            "attempt_id": "net-input",
            "usage": usage,
        }])
        self.assertIn("cache 88.9%", text)
        self.assertNotIn("cache 800.0%", text)

    def test_event_rotation_keeps_latest_lines(self):
        events_path = self.monitor_dir / "events.jsonl"
        self.monitor_dir.mkdir(parents=True, exist_ok=True)
        with patch.object(monitor, "EVENTS_MAX_BYTES", 512), \
             patch.object(monitor, "EVENTS_KEEP_LINES", 5):
            with events_path.open("w", encoding="utf-8") as handle:
                for index in range(40):
                    handle.write(json.dumps({"event": "old", "n": index, "pad": "x" * 40}) + "\n")
            self.assertGreater(events_path.stat().st_size, 512)
            monitor.record_run_progress("rotate-attempt", summary="rotation tail")
        lines = events_path.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 5)
        self.assertIn("rotation tail", lines[-1])
        self.assertEqual(list(self.monitor_dir.glob(".runs.*")), [])

    def test_open_monitor_window_dry_run_and_invalid_interval(self):
        result = monitor.open_monitor_window(interval=1.5, dry_run=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["session"], "cowork-monitor")
        self.assertIn("manage.py monitor --follow", result["command"])
        self.assertIn("--interval 1.5", result["command"])
        with self.assertRaises(ValueError):
            monitor.open_monitor_window(interval=0, dry_run=True)


class MonitorCliTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _cli_json(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(args))
        return code, json.loads(out.getvalue())

    def test_manage_monitor_json_and_open_dry_run(self):
        monitor.record_run_start(
            "attempt-cli", task_id="task-cli", member="deepseek_ro", role="reviewer",
            mode="read-only", session_id="deepseek-session-cli",
        )
        monitor.record_run_progress("attempt-cli", summary="DeepSeek progress")
        monitor.record_run_end(
            "attempt-cli", outcome="ok", duration_ms=500,
            usage={"inputTokens": 20, "cacheReadTokens": 10, "outputTokens": 3},
        )
        code, payload = self._cli_json("monitor", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["runs"][0]["attempt_id"], "attempt-cli")
        self.assertIn("DeepSeek progress", payload["text"])
        code, payload = self._cli_json("monitor", "--open", "--dry-run", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(payload["window"]["session"], "cowork-monitor")
        self.assertTrue(payload["window"]["dry_run"])
        self.assertIn("monitor --follow", payload["window"]["command"])
        code, payload = self._cli_json("monitor", "--json", "--limit", "0")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])

    def test_monitor_runs_mcp_tool(self):
        from cowork import mcp_server
        monitor.record_run_start("mcp-run", task_id="mcp-task", member="codex_ro")
        result = mcp_server.monitor_runs(False, 20)
        self.assertTrue(result["ok"])
        self.assertEqual(result["runs"][0]["attempt_id"], "mcp-run")
        self.assertIn("codex_ro", result["text"])

    def _fake_resolve(self, name, *args, **kwargs):
        return f"/fake/{name}"

    def test_resume_pi_codex_deepseek_commands_and_missing_errors(self):
        cwd = str(self.root)
        pi_sid = "33333333-3333-4333-8333-333333333331"
        pi_file = self.root / f"2026-12-22T00-00-00-000Z_{pi_sid}.jsonl"
        pi_file.write_text(
            json.dumps({"type": "session", "id": pi_sid, "cwd": cwd}) + "\n",
            encoding="utf-8",
        )
        sessions.record_task_session(
            "task-pi", member="gemini_pi", protocol="pi", session_id=pi_sid,
            session_file=str(pi_file), cwd=cwd, status="completed",
            model="gemini-pro", effort="low",
        )
        codex_sid = "codex-session-1"
        sessions.record_task_session(
            "task-codex", member="codex_ro", worker_member="codex", protocol="codex",
            session_id=codex_sid, cwd=cwd, status="completed",
            model="gpt-5", effort="low", mode="read-only",
        )
        deepseek_sid = "deepseek-session-1"
        sessions.record_task_session(
            "task-deepseek", member="deepseek_ro", worker_member="deepseek", protocol="deepseek",
            session_id=deepseek_sid, cwd=cwd, status="completed",
            model="deepseek-reasoner", effort="low", mode="read-only",
        )
        with patch.object(dispatch, "resolve_bin", side_effect=self._fake_resolve):
            code, pi_payload = self._cli_json(
                "resume", "--task-id", "task-pi", "--dry-run", "--json",
            )
            self.assertEqual(code, 0)
            self.assertEqual(pi_payload["protocol"], "pi")
            self.assertIn("/fake/pi --approve --session", pi_payload["command"])
            self.assertIn(str(pi_file), pi_payload["command"])

            code, codex_payload = self._cli_json(
                "resume", "--task-id", "task-codex", "--dry-run", "--json",
            )
            self.assertEqual(code, 0)
            self.assertEqual(codex_payload["protocol"], "codex")
            self.assertIn(f"resume {codex_sid}", codex_payload["command"])

            code, deepseek_payload = self._cli_json(
                "resume", "--task-id", "task-deepseek", "--dry-run", "--json",
            )
            self.assertEqual(code, 0)
            self.assertEqual(deepseek_payload["protocol"], "deepseek")
            self.assertIn("ds", deepseek_payload["command"])
            self.assertIn(f"--resume {deepseek_sid}", deepseek_payload["command"])

            code, missing = self._cli_json(
                "resume", "--task-id", "missing-task", "--dry-run", "--json",
            )
            self.assertEqual(code, 1)
            self.assertFalse(missing["ok"])
            self.assertIn("未找到任务会话", missing["reason"])

        bad_sid = "44444444-4444-4444-8444-444444444441"
        sessions.record_task_session(
            "task-pi-missing-file", member="gemini_pi", protocol="pi",
            session_id=bad_sid,
            session_file=str(self.root / f"missing_{bad_sid}.jsonl"),
            cwd=cwd, status="completed",
        )
        code, missing_file = self._cli_json(
            "resume", "--task-id", "task-pi-missing-file", "--dry-run", "--json",
        )
        self.assertEqual(code, 1)
        self.assertIn("找不到 Pi 会话文件", missing_file["reason"])

    def test_resume_member_filter_and_real_open(self):
        cwd = str(self.root)
        codex_sid = "codex-filter-1"
        pi_sid = "33333333-3333-4333-8333-333333333332"
        sessions.record_task_session(
            "shared-task", member="codex_ro", worker_member="codex", protocol="codex",
            session_id=codex_sid, cwd=cwd, status="completed", model="gpt-5",
            effort="low", mode="read-only",
        )
        sessions.record_task_session(
            "shared-task", member="gemini_pi", protocol="pi", session_id=pi_sid,
            cwd=cwd, status="completed", model="gemini-pro", effort="low",
        )
        with patch.object(dispatch, "resolve_bin", side_effect=self._fake_resolve):
            code, payload = self._cli_json(
                "resume", "--task-id", "shared-task", "--member", "codex_ro",
                "--dry-run", "--json",
            )
            self.assertEqual(code, 0)
            self.assertEqual(payload["protocol"], "codex")

            code, unknown = self._cli_json(
                "resume", "--task-id", "shared-task", "--member", "antigravity",
                "--dry-run", "--json",
            )
            self.assertEqual(code, 1)
            self.assertIn("未找到成员", unknown["reason"])

            with patch.object(dispatch, "resolve_bin", side_effect=self._fake_resolve), \
                 patch.object(cli.terminal_io, "open_new_terminal", return_value={
                     "macos_window_id": "999",
                 }) as opened:
                code, opened_payload = self._cli_json(
                    "resume", "--task-id", "shared-task", "--member", "codex_ro", "--json",
                )
            self.assertEqual(code, 0)
            self.assertFalse(opened_payload["dry_run"])
            self.assertEqual(opened_payload["terminal"]["macos_window_id"], "999")
            opened.assert_called_once()
            self.assertIn(f"resume {codex_sid}", opened.call_args.args[0])
            self.assertTrue(opened.call_args.kwargs.get("activate"))


class DefaultHeadlessSandboxTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_codex_default_terminal_false_uses_read_only_sandbox_usage_and_monitor(self):
        output_file = {}

        def fake_run(cmd, **kwargs):
            output_file["path"] = cmd[cmd.index("-o") + 1]
            Path(output_file["path"]).write_text("CODEX_OK", encoding="utf-8")
            stdout = "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "codex-mon-session"}),
                json.dumps({"type": "item.completed", "item": {
                    "type": "agent_message", "text": "working on task",
                }}),
                json.dumps({"type": "turn.completed", "usage": {
                    "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3,
                }}),
                json.dumps({"type": "turn.completed", "usage": {
                    "input_tokens": 15, "cached_input_tokens": 5, "output_tokens": 4,
                }}),
            ]) + "\n"
            return Mock(returncode=0, stdout=stdout, stderr="")

        with patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), \
             patch.object(dispatch.subprocess, "run", side_effect=fake_run) as run:
            result = dispatch.dispatch_cli(
                "codex_ro", "hello", cwd=str(self.root),
                task_kind="research", task_profile="research",
                main_cli="deepseek", main_session_id="main-monitor",
            )
        self.assertEqual(result, "CODEX_OK")
        cmd = run.call_args.args[0]
        self.assertIn("--sandbox", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        binding = sessions.list_bindings()[0]
        self.assertEqual(binding["usage_totals"]["input_tokens"], 25)
        self.assertEqual(binding["usage_totals"]["cached_input_tokens"], 7)
        self.assertEqual(binding["usage_totals"]["output_tokens"], 7)
        runs = monitor.list_runs()
        self.assertEqual(len(runs), 1)
        run_row = runs[0]
        self.assertEqual(run_row["member"], "codex_ro")
        self.assertEqual(run_row["mode"], "read-only")
        self.assertEqual(run_row["status"], "completed")
        self.assertEqual(run_row["session_id"], "codex-mon-session")
        self.assertEqual(run_row["usage"]["input_tokens"], 25)
        monitor_dir = monitor._monitor_dir()
        self.assertTrue((monitor_dir / "events.jsonl").is_file())
        self.assertTrue((monitor_dir / "live.log").is_file())
        events_text = (monitor_dir / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("working on task", events_text)
        live_text = (monitor_dir / "live.log").read_text(encoding="utf-8")
        self.assertIn("working on task", live_text)

    def test_deepseek_default_terminal_false_read_only_usage_monitor_and_owner_main(self):
        stdout = "\n".join([
            json.dumps({"type": "session", "sessionId": "deepseek-mon-session"}),
            json.dumps({"type": "status", "phase": "step_end", "usage": {
                "inputTokens": 13, "cacheReadTokens": 5, "outputTokens": 2,
            }}),
            json.dumps({
                "type": "final", "sessionId": "deepseek-mon-session",
                "reason": {"kind": "completed"}, "text": "DEEPSEEK_OK",
            }),
        ]) + "\n"
        mock_process = Mock(returncode=0, stdout=stdout, stderr="")
        with patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
             patch.object(dispatch.subprocess, "run", return_value=mock_process) as run:
            result = dispatch.dispatch_cli(
                "deepseek_ro", "检查任务", cwd=str(self.root),
                task_kind="research", task_profile="research",
                main_cli="codex", main_session_id="main-deepseek-monitor",
                task_id="task-deepseek-monitor",
            )
        self.assertEqual(result, "DEEPSEEK_OK")
        cmd = run.call_args.args[0]
        self.assertIn("--permission-mode", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "read-only")
        record = sessions.get_task_session("task-deepseek-monitor", worker="deepseek_ro")
        self.assertEqual(record["session_id"], "deepseek-mon-session")
        self.assertEqual(record["owner_main"], {
            "main_cli": "codex", "main_session_id": "main-deepseek-monitor",
        })
        runs = monitor.list_runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "completed")
        self.assertEqual(runs[0]["usage"]["inputTokens"], 13)
        self.assertIn("DEEPSEEK_OK", (monitor._monitor_dir() / "events.jsonl").read_text(encoding="utf-8"))


class CodexUsageAccumulationTests(unittest.TestCase):
    def test_multi_turn_completed_usage_is_summed(self):
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "codex-usage-session"}),
            json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3,
            }}),
            json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 15, "cached_input_tokens": 5, "output_tokens": 4,
            }}),
        ])
        parsed = sessions.parse_codex_output(stdout)
        self.assertEqual(parsed["session_id"], "codex-usage-session")
        self.assertEqual(parsed["usage"], {
            "input_tokens": 25,
            "cached_input_tokens": 7,
            "output_tokens": 7,
        })

    def test_single_turn_usage_keeps_original_values(self):
        original = {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3}
        stdout = json.dumps({"type": "turn.completed", "usage": original})
        parsed = sessions.parse_codex_output(stdout)
        self.assertEqual(parsed["usage"], original)


class ZombieRunPidLivenessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.mon_dir = self.root / "monitor"
        self.mon_dir.mkdir(parents=True)
        self.env_patch = patch.dict(os.environ, {
            "COWORK_MONITOR_DIR": str(self.mon_dir),
            "COWORK_USAGE_FILE": str(self.root / "ledger.jsonl"),
            "COWORK_SESSIONS_FILE": str(self.root / "sessions.json"),
            "COWORK_TASK_SESSIONS_FILE": str(self.root / "task_sessions.json"),
            "COWORK_QUOTA_FILE": str(self.root / "quota.json"),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_record_run_pid_and_liveness_signature_detect_process_exit(self):
        from cowork import dashboard

        proc = subprocess.Popen(["/bin/sh", "-c", "sleep 30"])
        try:
            monitor.record_run_start("run-live", task_id="t-pid", member="doubao_ro", pid=os.getpid())
            updated = monitor.record_run_pid("run-live", proc.pid)
            self.assertIsNotNone(updated)
            self.assertEqual(updated["pid"], proc.pid)
            self.assertEqual(monitor.running_liveness_signature(), (("run-live", True),))
            sig_alive = dashboard._signature()
        finally:
            proc.kill()
            proc.wait(timeout=5)
        self.assertEqual(monitor.running_liveness_signature(), (("run-live", False),))
        self.assertNotEqual(sig_alive, dashboard._signature())
        rows = monitor.list_runs()
        self.assertFalse(rows[0]["pid_alive"])
        self.assertEqual(monitor.list_runs(active_only=True), [])

    def test_reconcile_dead_runs_and_cleanup_state(self):
        dead = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
        dead.wait(timeout=5)
        monitor.record_run_start("alive-1", task_id="t1", member="doubao_ro", pid=os.getpid())
        monitor.record_run_start("dead-1", task_id="t2", member="doubao_ro", pid=dead.pid)
        monitor.record_run_start("legacy-old", task_id="t3", member="doubao_ro", pid=None)
        runs_file = self.mon_dir / "runs.json"
        data = json.loads(runs_file.read_text(encoding="utf-8"))
        for row in data["runs"]:
            if row["attempt_id"] == "legacy-old":
                row["started_ts"] -= 10000
                row["updated_ts"] -= 10000
        runs_file.write_text(json.dumps(data), encoding="utf-8")

        self.assertEqual(monitor.reconcile_dead_runs(max_age_sec=3600, dry_run=True), 2)
        self.assertEqual(len([r for r in monitor.list_runs() if r["status"] == "running"]), 3)
        res = cli.cleanup_state(stale_hours=1.0, dry_run=False)
        self.assertEqual(res["stale_runs"], 2)
        by_id = {r["attempt_id"]: r for r in monitor.list_runs()}
        self.assertEqual(by_id["alive-1"]["status"], "running")
        self.assertEqual(by_id["dead-1"]["status"], "stopped")
        self.assertEqual(by_id["dead-1"]["error"], "process_exited_without_end")
        self.assertEqual(by_id["legacy-old"]["status"], "stopped")
        self.assertEqual(by_id["legacy-old"]["error"], "stale_running_without_pid")

    def test_run_command_invokes_on_process_start_with_real_child_pid(self):
        seen: list[int] = []
        res = dispatch._run_command(
            ["/bin/sh", "-c", "echo ok"],
            cwd=str(self.root),
            env=dict(os.environ),
            timeout_sec=10,
            on_stdout_line=lambda _line: None,
            on_process_start=seen.append,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], int)
        self.assertGreater(seen[0], 0)
        self.assertNotEqual(seen[0], os.getpid())


if __name__ == "__main__":
    unittest.main()
