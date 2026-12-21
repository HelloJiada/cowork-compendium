import asyncio
import importlib
import inspect
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config, dispatch, reviews, terminal
from tests._helpers import patch_unpaused_team


class TerminalRunnerTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = f"cowork-test-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.env_patch = patch.dict(os.environ, {"COWORK_TMUX_SESSION": self.session})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.dir_patch = patch.object(terminal, "TERMINAL_DIR", self.root / "terminal")
        self.dir_patch.start()
        self.addCleanup(self.dir_patch.stop)
        self.addCleanup(self._kill_session)

    def _kill_session(self):
        subprocess.run(
            ["tmux", "kill-session", "-t", f"={self.session}"],
            capture_output=True,
            text=True,
        )

    def test_run_command_returns_output_and_keeps_visible_window(self):
        result = terminal.run_command(
            [sys.executable, "-c", "import sys; print('hello-terminal'); print('warn-line', file=sys.stderr)"],
            cwd=str(self.root),
            env=os.environ.copy(),
            timeout_sec=10,
            label="demo",
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("hello-terminal", result.stdout)
        self.assertIn("warn-line", result.stdout)
        self.assertNotIn("\x1b[", result.stdout)
        has_session = subprocess.run(
            ["tmux", "has-session", "-t", f"={self.session}"],
            capture_output=True,
        )
        self.assertEqual(has_session.returncode, 0)
        windows = subprocess.run(
            ["tmux", "list-windows", "-t", f"={self.session}", "-F", "#{window_name}"],
            capture_output=True,
            text=True,
        )
        self.assertIn("demo-", windows.stdout)
        metas = list((self.root / "terminal").glob("*/meta.json"))
        self.assertEqual(len(metas), 1)
        self.assertIn(self.session, metas[0].read_text(encoding="utf-8"))

    def test_non_zero_exit_code_and_output(self):
        result = terminal.run_command(
            ["/bin/bash", "-c", "echo oops-output; exit 3"],
            cwd=str(self.root),
            env=os.environ.copy(),
            timeout_sec=10,
            label="exit3",
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("oops-output", result.stdout)

    def test_timeout_kills_pane_process_and_reports(self):
        pid_file = self.root / "child.pid"
        code = (
            "import os, time;"
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid()));"
            "print('child-started', flush=True);"
            "time.sleep(30)"
        )
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            terminal.run_command(
                [sys.executable, "-c", code],
                cwd=str(self.root),
                env=os.environ.copy(),
                timeout_sec=1,
                label="slow",
            )
        self.assertIn("child-started", (ctx.exception.stderr or "") + (ctx.exception.output or ""))
        self.assertTrue(pid_file.is_file())
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 3
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
                break
            except PermissionError:
                break
            time.sleep(0.05)
        self.assertFalse(alive, f"timeout left orphan process {pid}")
        windows = subprocess.run(
            ["tmux", "list-windows", "-t", f"={self.session}", "-F", "#{window_name}"],
            capture_output=True,
            text=True,
        )
        self.assertNotIn("slow-", windows.stdout)

    def test_tmux_unavailable_returns_clear_error(self):
        with patch.object(terminal, "tmux_available", return_value=False):
            with self.assertRaisesRegex(ValueError, "tmux"):
                terminal.run_command(
                    ["/bin/echo", "x"],
                    cwd=str(self.root),
                    env=os.environ.copy(),
                    timeout_sec=5,
                    label="missing",
                )

    def test_run_command_keeps_visible_window_and_returns_output(self):
        result = terminal.run_command(
            ["/bin/bash", "-c", "echo terminal-ok"],
            cwd=str(self.root),
            env=os.environ.copy(),
            timeout_sec=10,
            label="claude",
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("terminal-ok", result.stdout)
        windows = subprocess.run(
            ["tmux", "list-windows", "-t", f"={self.session}", "-F", "#{window_name}"],
            capture_output=True,
            text=True,
        )
        self.assertIn("claude-", windows.stdout)


class TerminalApiTests(unittest.TestCase):
    def test_reviews_job_fields_allow_terminal(self):
        self.assertIn("terminal", reviews._CLI_JOB_FIELDS)
        self.assertIn("terminal", reviews._DEEPSEEK_JOB_FIELDS)

    def test_mcp_tools_accept_and_forward_terminal(self):
        try:
            mcp_server = importlib.import_module("cowork.mcp_server")
        except ImportError as exc:
            self.fail(f"mcp server unavailable: {exc}")
        for tool in (mcp_server.dispatch_cli, mcp_server.start_cli_job,
                     mcp_server.dispatch_deepseek, mcp_server.start_deepseek_job):
            self.assertIn("terminal", inspect.signature(tool).parameters)
            self.assertIs(inspect.signature(tool).parameters["terminal"].default, True)

        with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_cli("claude", "task", terminal=True))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_cli_job("claude", "task", terminal=True))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._dispatch, "dispatch_deepseek", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_deepseek("task", author="claude", task_kind="doc_review", terminal=True))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_deepseek_job("task", author="claude", task_kind="doc_review", terminal=True))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_cli("claude", "task"))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_cli_job("claude", "task"))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._dispatch, "dispatch_deepseek", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_deepseek("task", author="claude", task_kind="doc_review"))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_deepseek_job("task", author="claude", task_kind="doc_review"))
        self.assertIs(call.call_args.kwargs["terminal"], True)

        with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_cli("claude", "task", terminal=False))
        self.assertIs(call.call_args.kwargs["terminal"], False)

        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_cli_job("claude", "task", terminal=False))
        self.assertIs(call.call_args.kwargs["terminal"], False)

        with patch.object(mcp_server._dispatch, "dispatch_deepseek", return_value="ok") as call:
            asyncio.run(mcp_server.dispatch_deepseek("task", author="claude", task_kind="doc_review", terminal=False))
        self.assertIs(call.call_args.kwargs["terminal"], False)

        with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j"}) as call:
            asyncio.run(mcp_server.start_deepseek_job("task", author="claude", task_kind="doc_review", terminal=False))
        self.assertIs(call.call_args.kwargs["terminal"], False)


if __name__ == "__main__":
    unittest.main()
