import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from cowork import cli, dispatch, mcp_server, quota, reviews
from tests._helpers import patch_unpaused_team


class QuotaCooldownTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "quota.json"
        self.now = datetime.fromisoformat("2026-12-10T10:00:00+08:00")

    def tearDown(self):
        self.temp.cleanup()

    def test_time_formats_expired_and_member_aliases(self):
        self.assertEqual(quota.parse_reset_at("10:30:22", now=self.now).hour, 10)
        self.assertEqual(quota.parse_reset_at("2026-12-10T11:00:00+08:00", now=self.now).hour, 11)
        with self.assertRaisesRegex(ValueError, "已过"):
            quota.parse_reset_at("09:59:00", now=self.now)
        with self.assertRaises(ValueError):
            quota.set_cooldown("no_such_member", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        claude = quota.set_cooldown("claude_adb", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        codex = quota.set_cooldown("codex_ro", "2026-12-10T11:30:00+08:00", path=self.path, now=self.now)
        self.assertEqual((claude["member"], codex["member"]), ("claude", "codex"))

    def test_prunes_and_allows_after_reset(self):
        quota.set_cooldown("claude", "2026-12-10T10:01:00+08:00", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "额度冷却中"):
            quota.check_available("claude", path=self.path, now=self.now)
        result = quota.list_cooldowns(path=self.path, now=datetime.fromisoformat("2026-12-10T10:02:00+08:00"))
        self.assertEqual(result["expired_pruned"], ["claude"])
        quota.check_available("claude", path=self.path, now=datetime.fromisoformat("2026-12-10T10:02:00+08:00"))
        self.assertEqual(json.loads(self.path.read_text())["cooldowns"], {})

    def test_symlink_refused(self):
        other = Path(self.temp.name) / "other.json"
        other.write_text('{"cooldowns": {}}')
        self.path.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.list_cooldowns(path=self.path, now=self.now)

    def test_dispatch_and_reviews_are_blocked_before_process(self):
        quota.set_cooldown("claude", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        with patch.dict(os.environ, COWORK_ACTIVE_PM="codex"), \
             patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_cli("antigravity", "prompt", reviewer="deepseek", task_kind="code")
            self.assertIn("冷却拦截", result)
            run.assert_not_called()
        with patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_deepseek("task", task_kind="research")
            self.assertIn("冷却拦截", result)
            run.assert_not_called()
        with patch.object(reviews.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(reviews, "database") as db, patch.object(reviews.subprocess, "Popen") as popen:
            result = reviews.start(timeout_sec=10)
            self.assertIn("冷却拦截", result["error"])
            db.assert_not_called()
            popen.assert_not_called()

    def test_cli_mcp_and_status_integrations_use_isolated_path(self):
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            out = __import__("io").StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "set", "--member", "codex_ro", "--reset-at", "2026-12-10T11:00:00+08:00", "--reason", "test"]), 0)
            self.assertIn('"member": "codex"', out.getvalue())
            self.assertIn("codex", cli.status()["quota_cooldowns"])
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "status"]), 0)
            self.assertIn('"codex"', out.getvalue())
            self.assertTrue(mcp_server.quota("status")["active"].get("codex"))
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "clear", "--member", "codex"]), 0)
            self.assertTrue(mcp_server.quota("set", member="codex", reset_at="2026-12-10T11:00:00+08:00", reason="mcp")["ok"])
            self.assertTrue(mcp_server.quota("clear", member="codex")["removed"])
            self.assertFalse(mcp_server.quota("status")["active"])

    def test_check_available_skips_bad_entries_and_is_read_only(self):
        original = {"claude": {"reset_at": "2026-12-10T11:00:00+08:00"},
                    "bad": {"reset_at": "not a date"}, "missing": {"reason": "broken"}}
        self.path.write_text(json.dumps({"cooldowns": original}), encoding="utf-8")
        quota.check_available("codex", path=self.path, now=self.now)
        self.assertEqual(json.loads(self.path.read_text()) ["cooldowns"], original)
        with self.assertRaisesRegex(ValueError, "额度冷却中"):
            quota.check_available("claude", path=self.path, now=self.now)
        self.assertEqual(json.loads(self.path.read_text())["cooldowns"], original)
        result = quota.list_cooldowns(path=self.path, now=self.now, prune=True)
        self.assertEqual(set(result["active"]), {"claude"})
        self.assertEqual(set(json.loads(self.path.read_text())["cooldowns"]), {"claude"})

    def test_check_available_does_not_create_files_or_directories(self):
        missing = Path(self.temp.name) / "new" / "quota.json"
        quota.check_available("codex", path=missing, now=self.now)
        self.assertFalse(missing.parent.exists())

    def test_symlink_parent_refused_for_read_and_write(self):
        real = Path(self.temp.name) / "real"
        real.mkdir()
        link = Path(self.temp.name) / "linked"
        link.symlink_to(real, target_is_directory=True)
        target = link / "quota.json"
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.list_cooldowns(path=target, now=self.now)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.set_cooldown("claude", "2026-12-10T11:00:00+08:00", path=target, now=self.now)

    def test_write_fsyncs_file_and_directory_and_uses_lock_file(self):
        with patch.object(quota.os, "fsync", wraps=quota.os.fsync) as fsync:
            quota.set_cooldown("codex", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        self.assertGreaterEqual(fsync.call_count, 2)
        self.assertTrue(Path(str(self.path) + ".lock").exists())

    def test_read_waits_for_writer_lock(self):
        quota.set_cooldown("codex", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        lock_fd = quota.os.open(str(self.path) + ".lock", quota.os.O_RDONLY)
        quota.fcntl.flock(lock_fd, quota.fcntl.LOCK_EX)
        started = threading.Event()
        finished = threading.Event()

        def read_status():
            started.set()
            quota.list_cooldowns(path=self.path, now=self.now, prune=False)
            finished.set()

        worker = threading.Thread(target=read_status)
        worker.start()
        self.assertTrue(started.wait(1))
        time.sleep(0.05)
        self.assertFalse(finished.is_set())
        quota.fcntl.flock(lock_fd, quota.fcntl.LOCK_UN)
        quota.os.close(lock_fd)
        worker.join(1)
        self.assertTrue(finished.is_set())


if __name__ == "__main__":
    unittest.main()
