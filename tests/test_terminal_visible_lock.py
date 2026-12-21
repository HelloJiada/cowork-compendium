import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, terminal
from tests._helpers import patch_unpaused_team


class VisibleTerminalLockTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = f"cowork-vis-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.env_patch = patch.dict(
            os.environ,
            {"COWORK_TMUX_SESSION": self.session, "COWORK_TERMINAL_AUTO_OPEN": "0"},
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        for target, value in (
            ("TERMINAL_DIR", self.root / "terminal"),
            ("TERMINALS_FILE", self.root / "terminals" / "terminals.json"),
        ):
            patcher = patch.object(terminal, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._kill_session)

    def _kill_session(self):
        subprocess.run(
            ["tmux", "kill-session", "-t", f"={self.session}"],
            capture_output=True,
            text=True,
        )

    def test_lock_acquire_conflict_release_and_list(self):
        entry = terminal.acquire_terminal_lock(
            "tmux:cowork:@1",
            member="xiaolongbao",
            session="cowork",
            window_id="@1",
            window_name="xiaolongbao-aaaa",
            attempt="att-1",
        )
        self.assertEqual(entry["status"], "locked")
        self.assertIsNone(entry["released_at"])
        with self.assertRaisesRegex(ValueError, "终端已被锁定"):
            terminal.acquire_terminal_lock(
                "tmux:cowork:@1",
                member="claude",
                session="cowork",
                window_id="@1",
                window_name="claude-bbbb",
            )
        terminal.update_terminal_lock("tmux:cowork:@1", macos_window_id="22081", tty="/dev/ttys005")
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["macos_window_id"], "22081")
        self.assertEqual(rows[0]["status"], "locked")
        terminal.release_terminal_lock("tmux:cowork:@1")
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["status"], "released")
        self.assertIsNotNone(rows[0]["released_at"])
        terminal.acquire_terminal_lock(
            "tmux:cowork:@1",
            member="xiaolongbao",
            session="cowork",
            window_id="@1",
            window_name="xiaolongbao-cccc",
        )
        self.assertEqual(terminal.list_terminals()[0]["status"], "locked")
        with self.assertRaisesRegex(ValueError, "无效的终端 ID"):
            terminal.acquire_terminal_lock(
                "bad id;rm", member="x", session="s", window_id="@1", window_name="w",
            )

    def test_run_command_creates_interactive_shell_and_releases_lock(self):
        result = terminal.run_command(
            [sys.executable, "-c", "print('worker-done')"],
            cwd=str(self.root),
            env=os.environ.copy(),
            timeout_sec=10,
            label="visible",
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("worker-done", result.stdout)
        rows = terminal.list_terminals()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "released")
        self.assertIsNotNone(rows[0]["released_at"])
        self.assertIsNone(rows[0]["macos_window_id"])
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", f"={self.session}", "-F", "#{pane_id}"],
            capture_output=True, text=True,
        ).stdout.split()
        self.assertGreaterEqual(len(panes), 2)
        shell_pane = rows[0].get("pane_id")
        self.assertTrue(shell_pane)
        all_panes = subprocess.run(
            ["tmux", "list-panes", "-t", f"={self.session}", "-F", "#{pane_id} #{pane_dead}"],
            capture_output=True, text=True,
        ).stdout
        alive_shell = [line.split()[0] for line in all_panes.splitlines() if line.endswith(" 0")]
        self.assertTrue(alive_shell)
        subprocess.run(
            ["tmux", "send-keys", "-t", alive_shell[0], "echo INTERACTIVE_OK", "Enter"],
            check=True,
        )
        deadline = time.monotonic() + 3
        captured = ""
        while time.monotonic() < deadline:
            captured = subprocess.run(
                ["tmux", "capture-pane", "-p", "-t", alive_shell[0]],
                capture_output=True, text=True,
            ).stdout
            if "INTERACTIVE_OK" in captured:
                break
            time.sleep(0.1)
        self.assertIn("INTERACTIVE_OK", captured)
        meta = json.loads(next((self.root / "terminal").glob("*/meta.json")).read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "released")
        self.assertIn("terminal_id", meta)
        self.assertIn("shell_pane", meta)

    def test_auto_open_records_visible_terminal_fields(self):
        fake = {"macos_window_id": "33333", "tty": "/dev/ttys009", "term_session_id": "UUID-1"}
        with patch.object(terminal, "auto_open_enabled", return_value=True), \
             patch.object(terminal, "open_visible_terminal", return_value=fake) as opened:
            result = terminal.run_command(
                [sys.executable, "-c", "print('visible-ok')"],
                cwd=str(self.root),
                env=os.environ.copy(),
                timeout_sec=10,
                label="autoopen",
            )
        self.assertEqual(result.returncode, 0)
        opened.assert_called_once()
        rows = terminal.list_terminals()
        self.assertEqual(rows[0]["macos_window_id"], "33333")
        self.assertEqual(rows[0]["tty"], "/dev/ttys009")
        self.assertEqual(rows[0]["term_session_id"], "UUID-1")
        self.assertEqual(rows[0]["status"], "released")
        meta = json.loads(next((self.root / "terminal").glob("*/meta.json")).read_text(encoding="utf-8"))
        self.assertEqual(meta["macos_window_id"], "33333")
        self.assertEqual(meta["term_session_id"], "UUID-1")

    def test_open_visible_terminal_parses_new_osascript_window(self):
        calls = []

        def fake_osascript(script, timeout=8.0):
            calls.append(script)
            if "get id of windows" in script:
                return "100, 101" if len([c for c in calls if "get id of windows" in c]) == 1 else "100, 101, 202"
            if "do script" in script:
                return ""
            if "get tty" in script:
                return "/dev/ttys007"
            return ""

        with patch.object(terminal, "auto_open_enabled", return_value=True), \
             patch.object(terminal, "_osascript", side_effect=fake_osascript), \
             patch.object(terminal, "_tmux", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             patch.object(terminal, "_term_session_id_for_tty", return_value="TS-UUID"):
            result = terminal.open_visible_terminal("cowork", "@5")
        self.assertEqual(result, {
            "macos_window_id": "202",
            "tty": "/dev/ttys007",
            "term_session_id": "TS-UUID",
        })
        self.assertTrue(any('do script "tmux attach -t cowork"' in call for call in calls))

    def test_auto_open_disabled_via_env(self):
        with patch.object(terminal, "AUTO_OPEN", True):
            self.assertFalse(terminal.auto_open_enabled())
        with patch.dict(os.environ, {"COWORK_TERMINAL_AUTO_OPEN": "1"}):
            self.assertTrue(terminal.auto_open_enabled())

    def test_cli_terminals_listing(self):
        terminal.acquire_terminal_lock(
            "tmux:cowork:@9",
            member="xiaolongbao",
            session="cowork",
            window_id="@9",
            window_name="xiaolongbao-demo",
            macos_window_id="44444",
        )
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["terminals", "--json"]), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["terminals"][0]["terminal_id"], "tmux:cowork:@9")
        self.assertEqual(payload["terminals"][0]["status"], "locked")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["terminals"]), 0)
        self.assertIn("xiaolongbao-demo", output.getvalue())
        self.assertIn("status=locked", output.getvalue())


if __name__ == "__main__":
    unittest.main()
