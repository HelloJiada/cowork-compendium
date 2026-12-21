import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, cli, config, dispatch, sessions, terminal
from tests._helpers import patch_unpaused_team


class SessionLockAndStallTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.team = config.load_team()
        self.team["pm"] = "codex"
        self.team["dispatch_prompts"]["member_prefixes"] = {}

    def test_session_dispatch_lock_blocks_second_writer_and_releases(self):
        with sessions.dispatch_session_lock(
            "pi", "11111111-1111-1111-1111-111111111111", task_id="task-1", member="xiaolongbao"
        ):
            with self.assertRaisesRegex(ValueError, "正被另一派单占用.*task-1"):
                with sessions.dispatch_session_lock("pi", "11111111-1111-1111-1111-111111111111"):
                    pass
        with sessions.dispatch_session_lock("pi", "11111111-1111-1111-1111-111111111111"):
            pass
        # Different protocol on same id does not conflict on lock key, but same session does after release.
        with sessions.dispatch_session_lock("deepseek", "11111111-1111-1111-1111-111111111111"):
            pass

    def test_interactive_dispatch_rejects_locked_session_without_opening_terminal(self):
        sid = "22222222-2222-2222-2222-222222222222"
        folder = self.root / ".pi" / "agent" / "sessions" / "--test--"
        folder.mkdir(parents=True)
        sfile = folder / f"2026-12-19T00-00-00-000Z_{sid}.jsonl"
        sfile.write_text(json.dumps({"type": "session", "id": sid, "cwd": str(self.root)}) + "\n")
        sessions.record_task_session(
            "task-locked", member="xiaolongbao", protocol="pi", session_id=sid,
            session_file=str(sfile), cwd=str(self.root), status="completed",
        )
        with sessions.dispatch_session_lock("pi", sid, task_id="other"):
            with patch.object(Path, "home", return_value=self.root), \
                 patch.object(dispatch, "load_team", return_value=self.team), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
                 patch.object(terminal, "open_new_terminal") as opened:
                result = dispatch.dispatch_cli(
                    "xiaolongbao", "任务", task_kind="research", cwd=str(self.root),
                    terminal=True, task_id="task-locked", timeout_sec=5,
                )
        self.assertIn("[ERROR]", result)
        self.assertIn("正被另一派单占用", result)
        opened.assert_not_called()

    def test_stall_detection_fails_releases_locks_and_closes_terminal(self):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(terminal, "open_new_terminal", return_value={
                 "macos_window_id": "810", "tty": "/dev/ttys081", "term_session_id": "STALL-TERM-1",
             }), \
             patch.object(terminal, "read_terminal_contents", return_value="pi ❯ static"), \
             patch.object(terminal, "send_terminal_input"), \
             patch.object(terminal, "wait_pi_session_file", return_value=None), \
             patch.object(terminal, "window_exists", return_value=False), \
             patch.object(terminal, "close_terminal_window") as closed, \
             patch.dict(os.environ, {"COWORK_INTERACTIVE_STALL_SEC": "1"}):
            started = time.monotonic()
            result = dispatch.dispatch_cli(
                "xiaolongbao", "任务停滞测试", task_kind="research", cwd=str(self.root),
                terminal=True, task_id="task-stall",
            )
            elapsed = time.monotonic() - started
        self.assertIn("[ERROR]", result)
        self.assertIn("无新进展", result)
        self.assertLess(elapsed, 8)
        closed.assert_called_once_with("810", tty="/dev/ttys081")
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["status"], "released")
        self.assertEqual(budget.summarize()["by_outcome"]["error"], 1)

    def test_prompt_attribution_ignores_user_typed_messages(self):
        sid_holder: dict[str, str] = {}

        def fake_open(command):
            sid_holder["sid"] = command.split("--session-id ")[1].split()[0]
            return {"macos_window_id": "811", "tty": "/dev/ttys082", "term_session_id": "ATTR-TERM-1"}

        session_file = self.root / "attr.jsonl"
        session_file.write_text("\n".join([
            '{"type":"message","message":{"role":"user","content":[{"type":"text","text":"用户自己打的"}]}}',
            '{"type":"message","message":{"role":"assistant","content":[{"type":"text","text":"USER_TYPED_REPLY"}]}}',
            '{"type":"message","message":{"role":"user","content":[{"type":"text","text":"派单任务"}]}}',
            '{"type":"message","message":{"role":"assistant","content":[{"type":"text","text":"DISPATCH_REPLY"}]}}',
        ]) + "\n", encoding="utf-8")
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/pi"), \
             patch.object(terminal, "open_new_terminal", side_effect=fake_open), \
             patch.object(terminal, "read_terminal_contents", return_value="pi ❯"), \
             patch.object(terminal, "send_terminal_input"), \
             patch.object(terminal, "wait_pi_session_file", return_value=session_file), \
             patch.object(terminal, "window_exists", return_value=False):
            result = dispatch.dispatch_cli(
                "xiaolongbao", "派单任务", task_kind="research", cwd=str(self.root),
                terminal=True, task_id="task-attr", timeout_sec=5,
            )
        self.assertTrue(result.startswith("DISPATCH_REPLY\n\n[session_id: "))
        self.assertNotIn("USER_TYPED_REPLY", result)

    def test_submit_is_focusless_and_close_terminal_cleans_tty(self):
        calls = []
        with patch.object(terminal, "_osascript", side_effect=lambda script, timeout=8.0: calls.append(script) or ""):
            terminal.submit_terminal_input("999")
        self.assertIn('do script ""', calls[0])
        self.assertIn("in (selected tab of window id 999)", calls[0])
        self.assertNotIn("System Events", calls[0])
        self.assertNotIn("activate", calls[0])
        calls.clear()
        with patch.object(terminal, "_osascript", side_effect=lambda script, timeout=8.0: calls.append(script) or ""):
            terminal.send_terminal_input("999", "第一行\n第二行\tX")
        self.assertIn("[200~", calls[0])
        self.assertIn("[201~", calls[0])
        self.assertIn("ASCII character 10", calls[0])
        self.assertIn("ASCII character 9", calls[0])
        self.assertIn("第一行", calls[0])
        self.assertIn("第二行", calls[0])

        with patch.object(terminal, "_osascript") as osa, \
             patch.object(terminal.subprocess, "run", return_value=subprocess_result("")):
            terminal.close_terminal_window("999", tty="/dev/ttys099")
        self.assertTrue(osa.called)
        self.assertIn("close window id 999", osa.call_args.args[0])

        import io
        from contextlib import redirect_stdout
        with patch.object(terminal, "close_terminal_window") as close, \
             patch.object(terminal, "list_terminals", return_value=[]), \
             redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["terminals", "--close-window", "999", "--tty", "/dev/ttys099", "--json"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])
        close.assert_called_once_with("999", tty="/dev/ttys099")


def subprocess_result(stdout: str):
    import subprocess
    return subprocess.CompletedProcess([], 0, stdout, "")


if __name__ == "__main__":
    unittest.main()
