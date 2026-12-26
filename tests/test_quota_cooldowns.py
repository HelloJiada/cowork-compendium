import json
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
        with patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_cli("agy_rw", "prompt", reviewer="deepseek", task_kind="code", task_profile="development")
            self.assertIn("冷却拦截", result)
            run.assert_not_called()
        with patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_deepseek("task", task_kind="research", task_profile="research")
            self.assertIn("冷却拦截", result)
            run.assert_not_called()
        with patch.object(reviews.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(reviews, "database") as db, patch.object(reviews.subprocess, "Popen") as popen:
            result = reviews.start_job("cli", member="codex_ro", prompt="prompt", task_kind="research", task_profile="research", timeout_sec=10)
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

    def test_dynamic_low_quota_expiry_persistence_and_cli_mcp(self):
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            # Setting low quota preserves cooldowns and supports optional reset_at.
            quota.set_cooldown("claude", "2026-12-10T11:00:00+08:00", reason="cd", path=self.path, now=self.now)
            low = quota.set_low_quota(
                "grok_ro", "Free 档剩余不多", reset_at="2026-12-10T10:30:00+08:00",
                path=self.path, now=self.now,
            )
            self.assertEqual(low["member"], "grok")
            self.assertEqual(low["reset_at"], "2026-12-10T10:30:00+08:00")
            # Low quota does NOT hard-block check_available.
            quota.check_available("grok", path=self.path, now=self.now)
            # Cooldown is preserved alongside low_quota.
            snap = quota.list_cooldowns(path=self.path, now=self.now, prune=False)
            self.assertIn("claude", snap["active"])
            self.assertIn("grok", snap["low_quota"])
            # Unified availability reflects precedence: cooldown > low_quota > available.
            avail_default = quota.member_availability(path=self.path, now=self.now)
            self.assertEqual(avail_default["codex"]["state"], "available")
            self.assertEqual(avail_default["gemini_pi"]["state"], "available")
            team_low = __import__("copy").deepcopy(__import__("cowork.config", fromlist=["load_team"]).load_team())
            team_low["members"]["codex"]["quota_status"] = "low"
            team_low["members"]["codex"]["quota_note"] = "低额度示例"
            avail = quota.member_availability(path=self.path, now=self.now, team=team_low)
            self.assertEqual(avail["claude"]["state"], "cooldown")
            self.assertFalse(avail["claude"]["available"])
            self.assertEqual(avail["claude"]["available_at"], "2026-12-10T11:00:00+08:00")
            self.assertEqual(avail["grok"]["state"], "low_quota")
            self.assertTrue(avail["grok"]["available"])
            self.assertEqual(avail["grok"]["available_at"], "2026-12-10T10:30:00+08:00")
            self.assertEqual(avail["grok"]["source"], "dynamic")
            self.assertEqual(avail["codex"]["state"], "low_quota")
            self.assertEqual(avail["codex"]["source"], "config")
            self.assertEqual(avail["gemini_pi"]["state"], "available")

            # After reset_at, dynamic low_quota expires automatically.
            later = datetime.fromisoformat("2026-12-10T10:31:00+08:00")
            pruned = quota.list_low_quota(path=self.path, now=later, prune=True)
            self.assertEqual(pruned["expired_pruned"], ["grok"])
            self.assertEqual(pruned["active"], {})
            self.assertEqual(quota.member_availability(path=self.path, now=later)["grok"]["state"], "available")

            # CLI & MCP low / clear-low commands + status/guide integration.
            out = __import__("io").StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli.main([
                    "quota", "low", "--member", "aws_quick", "--reason", "试用临期",
                    "--reset-at", "2026-12-10T12:00:00+08:00",
                ]), 0)
            self.assertIn('"member": "aws_quick"', out.getvalue())
            st = cli.status()
            self.assertIn("aws_quick", st["low_quota_members"])
            self.assertEqual(st["members"]["aws_quick"]["state"], "low_quota")
            guide_text = cli.render_guide(cli.guide_payload())
            self.assertIn("[LOW QUOTA:", guide_text)
            self.assertIn("[COOLDOWN:", guide_text)
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "clear-low", "--member", "aws_quick"]), 0)
            self.assertTrue(mcp_server.quota("low", member="grok", reason="mcp low")["ok"])
            self.assertIn("grok", mcp_server.quota("status")["low_quota"])
            self.assertTrue(mcp_server.quota("clear_low", member="grok")["removed"])
            self.assertNotIn("grok", mcp_server.quota("status")["low_quota"])

    def test_symlink_lock_raises_value_error_and_legacy_write_preserves_low_quota(self):
        # 1. Symlink .lock file is converted to ValueError (not raw OSError ELOOP) for both read & write.
        decoy = Path(self.temp.name) / "decoy.lock"
        decoy.write_text("decoy", encoding="utf-8")
        lock_file = Path(str(self.path) + ".lock")
        lock_file.symlink_to(decoy)
        with self.assertRaisesRegex(ValueError, "软链接额度锁文件"):
            quota.list_cooldowns(path=self.path, now=self.now, prune=False)
        with self.assertRaisesRegex(ValueError, "软链接额度锁文件"):
            quota.set_cooldown("codex", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        lock_file.unlink()

        # 2. Legacy _write preserves existing low_quota entries.
        quota.set_low_quota("grok", "keep-me", path=self.path, now=self.now)
        quota._write(self.path, {"claude": {"reset_at": "2026-12-10T11:00:00+08:00", "reason": "cd", "recorded_at": self.now.isoformat()}})
        snap = quota.list_cooldowns(path=self.path, now=self.now, prune=False)
        self.assertIn("claude", snap["active"])
        self.assertIn("grok", snap["low_quota"])

    def test_gate_check_skip_member_only_allows_paused_or_cooldown(self):
        from cowork import config, gate as gate_mod
        team = config.load_team()
        # Available and low_quota members CANNOT be skipped (fix_on_error policy).
        for ident in ("aws_quick", "codex", "deepseek"):
            with self.subTest(member=ident), self.assertRaisesRegex(ValueError, "禁止跳过调度"):
                gate_mod.check_skip_member(ident, team=team, quota_path=self.path, now=self.now)
        # Cooldown member CAN be skipped.
        quota.set_cooldown("aws_quick", "2026-12-10T11:00:00+08:00", reason="exhausted", path=self.path, now=self.now, team=team)
        res_cd = gate_mod.check_skip_member("aws_quick", team=team, quota_path=self.path, now=self.now)
        self.assertTrue(res_cd["ok"])
        self.assertEqual(res_cd["state"], "cooldown")
        # Paused member CAN be skipped.
        paused_team = __import__("copy").deepcopy(team)
        paused_team["members"]["claude"]["paused"] = True
        paused_team["members"]["claude"]["paused_reason"] = "停用"
        res_paused = gate_mod.check_skip_member("claude", team=paused_team, quota_path=self.path, now=self.now)
        self.assertTrue(res_paused["ok"])
        self.assertEqual(res_paused["state"], "paused")
        # CLI `gate check-skip` integration.
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            out = __import__("io").StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli.gate_main(["check-skip", "--member", "aws_quick"]), 0)
            self.assertIn('"state": "cooldown"', out.getvalue())
            out_err = __import__("io").StringIO()
            with patch("sys.stdout", out_err):
                self.assertEqual(cli.gate_main(["check-skip", "--member", "codex"]), 1)
            self.assertIn("禁止跳过调度", out_err.getvalue())

    def test_status_exposes_live_routing_and_review_candidates(self):
        from cowork import config
        team_low = __import__("copy").deepcopy(config.load_team())
        team_low["members"]["deepseek"]["quota_status"] = "low"
        team_low["members"]["deepseek"]["quota_note"] = "测试低额度"
        with patch.object(config, "load_team", return_value=team_low), \
             patch.object(cli, "load_team", return_value=team_low), \
             patch.object(quota, "load_team", return_value=team_low), \
             patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            quota.set_cooldown("grok", "2026-12-10T11:00:00+08:00", reason="rate limit", path=self.path, now=self.now)
            st = cli.status()
            self.assertIn("live_routing", st)
            self.assertIn("live_review_candidates", st)
            so = st["live_routing"]["second_opinion"]
            self.assertIn("codex_ro", so["available"])
            self.assertIn("aws_quick", so["available"])
            self.assertIn("doubao_ro", so["available"])
            self.assertIn("grok_ro", so["unavailable"])
            self.assertNotIn("grok_ro", so["available"])
            self.assertIn("deepseek_ro", so["low_quota"])
            self.assertEqual(st["live_routing"]["deterministic"]["available"], ["local_script"])
            rev_ids = [item["id"] for item in st["live_review_candidates"]]
            self.assertIn("aws_quick", rev_ids)
            self.assertIn("doubao", rev_ids)
            self.assertNotIn("grok", rev_ids)

    def test_fallback_candidates_and_dispatch_cooldown_hint(self):
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            quota.set_cooldown("grok", "2026-12-10T11:00:00+08:00", reason="usage limit", path=self.path, now=self.now)
            quota.set_low_quota("deepseek", "测试低额度备选", path=self.path, now=self.now)
            cands = quota.fallback_candidates(
                "grok_ro",
                task_kind="second_opinion",
                exclude_families=("gemini",),
                path=self.path,
                now=self.now,
            )
            channels = [c["channel"] for c in cands]
            self.assertEqual(channels[:3], ["codex_ro", "aws_quick", "doubao_ro"])
            self.assertNotIn("grok_ro", channels)
            self.assertTrue(all(c["family"] not in ("gemini", "grok") for c in cands))
            hint = quota.format_fallback_hint(
                "grok_ro",
                task_kind="second_opinion",
                exclude_families=("gemini",),
                path=self.path,
                now=self.now,
            )
            self.assertIn("[fallback-candidates]", hint)
            self.assertIn("codex_ro", hint)
            self.assertIn("aws_quick", hint)
            self.assertIn("doubao_ro", hint)
            self.assertIn("低额度备选", hint)

            with patch.object(dispatch.subprocess, "run") as run:
                blocked = dispatch.dispatch_cli(
                    "grok_ro", "check plan",
                    reviewer="antigravity",
                    task_kind="second_opinion",
                    task_profile="decision",
                )
                run.assert_not_called()
            self.assertIn("额度冷却中", blocked)
            self.assertIn("[fallback-candidates]", blocked)
            self.assertIn("doubao_ro", blocked)

            quota.clear_cooldown("grok", path=self.path)
            with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}):
                err_msg = dispatch._maybe_auto_cooldown(
                    "grok_ro",
                    "[ERROR] grok_ro exit=1",
                    team=None,
                    raw_texts=("Error: You've hit your usage limit",),
                    task_kind="second_opinion",
                    reviewer="antigravity",
                )
            self.assertIn("[auto-cooldown:", err_msg)
            self.assertIn("[fallback-candidates]", err_msg)
            self.assertIn("aws_quick", err_msg)
            self.assertIn("doubao_ro", err_msg)

    def test_deepseek_peak_hours_avoid_window(self):
        # Mon–Fri 09:00-12:00 & 14:00-18:00 Asia/Shanghai -> avoid_recommended=True (soft deprioritize, not blocked)
        morning_peak = datetime.fromisoformat("2026-12-23T10:30:00+08:00")  # Wed
        afternoon_peak = datetime.fromisoformat("2026-12-23T15:45:00+08:00")  # Wed
        lunch_break = datetime.fromisoformat("2026-12-23T12:30:00+08:00")  # Wed
        evening_off = datetime.fromisoformat("2026-12-23T18:15:00+08:00")  # Wed
        weekend_morning = datetime.fromisoformat("2026-12-26T10:30:00+08:00")  # Sat

        for ts, expected_window in ((morning_peak, "09:00-12:00"), (afternoon_peak, "14:00-18:00")):
            avail = quota.member_availability(path=self.path, now=ts)
            deepseek = avail["deepseek"]
            self.assertTrue(deepseek["available"])  # soft avoid, not hard-blocked
            self.assertTrue(deepseek["avoid_recommended"])
            self.assertEqual(deepseek["avoid_window"]["window"], expected_window)
            self.assertEqual(deepseek["state"], "low_quota")
            # Deprioritized behind normal and non-avoid low_quota members in review_candidates / fallback
            rev_ids = [item["id"] for item in quota.live_review_candidates(availability=avail)]
            self.assertEqual(rev_ids[-1], "deepseek")
            cands = quota.fallback_candidates("gemini_pi", task_kind="doc_review", availability=avail)
            self.assertEqual(cands[-1]["member"], "deepseek")

        for ts in (lunch_break, evening_off, weekend_morning):
            avail = quota.member_availability(path=self.path, now=ts)
            deepseek = avail["deepseek"]
            self.assertFalse(deepseek["avoid_recommended"])
            self.assertIsNone(deepseek["avoid_window"])
            self.assertIsNotNone(deepseek["avoid_windows_schedule"])

    def test_agy_timed_dynamic_mode_switching_expiry_and_isolation(self):
        from datetime import timedelta
        from cowork import config

        # 1. parse_duration supports d/h/m/s combinations and rejects invalid/non-positive values
        self.assertEqual(quota.parse_duration("2d21h"), timedelta(days=2, hours=21))
        self.assertEqual(quota.parse_duration("3h30m"), timedelta(hours=3, minutes=30))
        self.assertEqual(quota.parse_duration("45m"), timedelta(minutes=45))
        self.assertEqual(quota.parse_duration("90s"), timedelta(seconds=90))
        for bad_dur in ("", "   ", "0m", "0d0h", "-5m", "2w", "10", "30m1h", None):
            with self.subTest(bad_dur=bad_dur), self.assertRaises(ValueError):
                quota.parse_duration(bad_dur)  # type: ignore[arg-type]

        # 2. Only agy_worker (and its aliases/variants) and valid modes are accepted
        with self.assertRaisesRegex(ValueError, "仅支持 agy_worker"):
            quota.set_member_mode("codex", "high_quality", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不支持的成员模式"):
            quota.set_member_mode("agy_worker", "ultra", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不能同时指定"):
            quota.set_member_mode(
                "agy_worker", "high_quality",
                reset_at="2026-12-12T10:00:00+08:00", duration="1h",
                path=self.path, now=self.now,
            )
        with self.assertRaisesRegex(ValueError, "必须指定"):
            quota.set_member_mode("agy_worker", "high_quality", path=self.path, now=self.now)

        # 3. Set high_quality with duration, then mutate cooldowns & low_quota -> member_modes MUST survive!
        res = quota.set_member_mode(
            "agy_rw", "high_quality", duration="2d21h", reason="周重置前冲高上限",
            path=self.path, now=self.now,
        )
        expected_reset = (self.now + timedelta(days=2, hours=21)).isoformat()
        self.assertEqual(res["member"], "agy_worker")
        self.assertEqual(res["mode"], "high_quality")
        self.assertEqual(res["fallback_mode"], "cost_effective")
        self.assertEqual(res["reset_at"], expected_reset)

        quota.set_cooldown("grok", "2026-12-10T11:00:00+08:00", reason="cd", path=self.path, now=self.now)
        quota.set_low_quota("aws_quick", "low", reset_at="2026-12-10T12:00:00+08:00", path=self.path, now=self.now)
        quota.clear_cooldown("grok", path=self.path, now=self.now)
        quota.clear_low_quota("aws_quick", path=self.path, now=self.now)

        active = quota.active_member_mode("agy_worker", path=self.path, now=self.now)
        self.assertIsNotNone(active)
        self.assertEqual(active["mode"], "high_quality")
        self.assertEqual(active["reset_at"], expected_reset)

        # 4. Verify all 24 task_profiles & 8 task_kinds in apply_member_modes without mutating baseline team
        base_team = config.load_team()
        base_script_model = base_team["members"]["agy_worker"]["cli"]["task_profiles"]["script"]["model"]
        self.assertEqual(base_script_model, "gemini-2.5-flash-lite-low")

        with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            hq_team = quota.apply_member_modes(base_team, path=self.path, now=self.now)
            # Baseline team object is NOT mutated
            self.assertEqual(
                base_team["members"]["agy_worker"]["cli"]["task_profiles"]["script"]["model"],
                "gemini-2.5-flash-lite-low",
            )
            hq_cli = hq_team["members"]["agy_worker"]["cli"]
            allowed = set(hq_cli["allowed_models"])
            self.assertEqual(hq_cli["default_model"], "gemini-2.5-pro-high")
            self.assertEqual(hq_cli["default_effort"], "high")
            self.assertEqual(len(hq_cli["task_profiles"]), 24)
            self.assertIsNone(hq_cli["task_profiles"]["local"]["model"])

            light_6 = ("copy", "extract", "classify", "organize", "script", "screenshot")
            daily_9 = (
                "document", "simple_fix", "research", "development", "reconstruction",
                "design", "requirements", "code_review", "doc_review",
            )
            heavy_8 = (
                "visual_acceptance", "technical_plan", "cross_module", "debug",
                "architecture", "core_review", "decision", "breakthrough",
            )
            self.assertEqual(1 + len(light_6) + len(daily_9) + len(heavy_8), 24)
            for p in light_6:
                cmd, meta = dispatch.build_cli_command("agy_rw", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-flash-medium", p)
                self.assertEqual(meta["effective_effort"], "medium", p)
                self.assertEqual(meta["member_mode"], "high_quality", p)
                self.assertIn("gemini-2.5-flash-medium", allowed)
                self.assertIn("gemini-2.5-flash-medium", cmd)
            for p in daily_9:
                cmd, meta = dispatch.build_cli_command("agy_ro", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-pro-high", p)
                self.assertEqual(meta["effective_effort"], "high", p)
                self.assertEqual(meta["member_mode"], "high_quality", p)
                self.assertIn("gemini-2.5-pro-high", allowed)
            for p in heavy_8:
                cmd, meta = dispatch.build_cli_command("agy_rw", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-ultra-high", p)
                self.assertEqual(meta["effective_effort"], "high", p)
                self.assertEqual(meta["member_mode"], "high_quality", p)
                self.assertIn("gemini-2.5-ultra-high", allowed)

            # CLI status --json & quota mode / clear-mode integration
            st = cli.status()
            self.assertIn("agy_worker", st["member_modes"])
            self.assertEqual(st["members"]["agy_worker"]["active_mode"]["mode"], "high_quality")

            # Unisolated test runner guard returns None when path=None, COWORK_QUOTA_FILE unset, and COOLDOWN_FILE default
            with patch.dict("os.environ", {"COWORK_QUOTA_FILE": ""}), \
                 patch.object(quota, "COOLDOWN_FILE", quota._DEFAULT_COOLDOWN_FILE):
                self.assertTrue(quota._is_test_runner_unisolated(None))
                self.assertIsNone(quota.active_member_mode("agy_worker"))

            # 5. Auto-expiry immediately reverts to cost_effective without manual clear
            after_expiry = self.now + timedelta(days=2, hours=21, seconds=1)
            self.assertIsNone(quota.active_member_mode("agy_worker", path=self.path, now=after_expiry))
            with patch.object(quota, "_now", side_effect=lambda value: value or after_expiry):
                cmd_exp, meta_exp = dispatch.build_cli_command(
                    "agy_rw", "PROMPT", "/fake/agy", task_profile="script",
                )
                self.assertEqual(meta_exp["model"], "gemini-2.5-flash-lite-low")
                self.assertNotIn("member_mode", meta_exp)
                self.assertIn("gemini-2.5-flash-lite-low", cmd_exp)
            pruned = quota.list_member_modes(path=self.path, now=after_expiry, prune=True)
            self.assertEqual(pruned["expired_pruned"], ["agy_worker"])
            self.assertEqual(pruned["active"], {})

            # 6. CLI `quota mode` and `quota clear-mode` / `--mode cost_effective`
            buf = __import__("io").StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main([
                    "quota", "mode", "--member", "agy_worker", "--mode", "high_quality",
                    "--duration", "3h30m", "--reason", "cli test",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["mode"], "high_quality")

            buf2 = __import__("io").StringIO()
            with patch("sys.stdout", buf2):
                rc2 = cli.main(["quota", "clear-mode", "--member", "agy_worker"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())["removed"])
            self.assertIsNone(quota.active_member_mode("agy_worker", path=self.path, now=self.now))

            # Setting --mode cost_effective also clears override cleanly
            quota.set_member_mode("agy_worker", "high_quality", duration="1h", path=self.path, now=self.now)
            buf3 = __import__("io").StringIO()
            with patch("sys.stdout", buf3):
                rc3 = cli.main(["quota", "mode", "--member", "agy_worker", "--mode", "cost_effective"])
            self.assertEqual(rc3, 0)
            self.assertEqual(json.loads(buf3.getvalue())["mode"], "cost_effective")
            self.assertIsNone(quota.active_member_mode("agy_worker", path=self.path, now=self.now))


if __name__ == "__main__":
    unittest.main()
