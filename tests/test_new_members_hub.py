"""Unit tests for newly registered doubao (Doubao) and codebuddy (CodeBuddy) CLI members."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import config, dispatch, gate, monitor, quota, sessions
from cowork.adapters import CodeBuddyAdapter, DoubaoAdapter, get_adapter


class NewMembersHubTests(unittest.TestCase):
    def test_team_registration_and_cross_family_gates(self) -> None:
        team = config.load_team()
        expected = {
            "doubao": ("Doubao", "doubao", "doubao", "doubao-1.5-pro", True),
            "codebuddy": ("CodeBuddy", "tencent", "codebuddy", "hunyuan-turbo-free", False),
        }
        for member_id, (name, family, proto, model, is_dynamic) in expected.items():
            entry = team["members"][member_id]
            self.assertEqual(entry["name"], name)
            self.assertEqual(entry["family"], family)
            self.assertEqual(entry["cli"]["session_binding"], {"protocol": proto})
            if is_dynamic:
                self.assertTrue(entry["cli"]["dynamic_model"])
                self.assertEqual(entry["cli"]["default_model"], model)
            else:
                self.assertEqual(entry["cli"]["fixed_model"], model)
            self.assertIn(member_id, team["review_candidates"])
            self.assertEqual(team["pm_by_main_cli"][member_id], member_id)
            self.assertEqual(config.resolve_member_id(f"{member_id}_ro", team), member_id)
            self.assertEqual(config.resolve_member_id(f"{member_id}_rw", team), member_id)

        # Cross-family checks among the two new members and existing members
        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}):
            for author, reviewer in (
                ("doubao", "codebuddy"),
                ("codebuddy", "doubao"),
                ("gemini_pi", "doubao"),
                ("gemini_pi", "codebuddy"),
            ):
                res = gate.check_role(author, reviewer)
                self.assertEqual(res["author"], author)
                self.assertEqual(res["reviewer"], reviewer)

    def test_adapters_build_headless_and_interactive_commands(self) -> None:
        team = config.load_team()
        specs = dispatch._cli_specs(team)
        cases = (
            ("doubao_ro", DoubaoAdapter, "--permission-mode", "ask_always"),
            ("doubao_rw", DoubaoAdapter, "--permission-mode", "always_allow"),
            ("codebuddy_ro", CodeBuddyAdapter, "--permission-mode", "plan"),
            ("codebuddy_rw", CodeBuddyAdapter, "--permission-mode", "acceptEdits"),
        )
        for worker, cls, flag, value in cases:
            spec = specs[worker]
            proto = sessions.protocol_for(spec)
            self.assertIsNotNone(proto)
            adapter = get_adapter(proto)
            self.assertIsInstance(adapter, cls)
            cmd, _ = adapter.build_headless_command(
                worker,
                "hello",
                spec["executable"],
                spec=spec,
                task_profile="code_review",
                session={"protocol": proto, "resume_session_id": f"{proto}-sess-1"},
            )
            self.assertIn(flag, cmd)
            self.assertIn(value, cmd)
            self.assertIn("--output-format", cmd)
            self.assertIn("stream-json", cmd)
            self.assertIn("--resume", cmd)
            self.assertEqual(cmd[-2:], ["-p", "hello"])

            interactive = adapter.build_interactive_command(
                executable=spec["executable"],
                meta={"member": worker, "mode": sessions.worker_mode(worker, spec)},
                cwd=str(ROOT),
                session_id=f"{proto}-sess-1",
                resume=True,
            )
            self.assertIn("--resume", interactive)
            self.assertIn(f"{proto}-sess-1", interactive)

    def test_stream_json_parsing_and_monitor_summary(self) -> None:
        sample = (
            '{"type":"assistant","session_id":"sess-42","message":{"content":[{"type":"text","text":"working"}]}}\n'
            '{"type":"result","session_id":"sess-42","result":"done ok","usage":{"input_tokens":120,"output_tokens":30}}\n'
        )
        for proto in ("doubao", "codebuddy"):
            adapter = get_adapter(proto)
            parsed = adapter.parse_headless_output(sample)
            self.assertEqual(parsed["session_id"], "sess-42")
            self.assertEqual(parsed["text"], "done ok")
            self.assertIsNone(parsed["error"])
            summary, sid = monitor.summarize_stream_line(proto, sample.splitlines()[0])
            self.assertEqual(sid, "sess-42")
            self.assertIsNotNone(summary)

    def test_doubao_uses_deepseek_v3_for_heavy_reasoning(self) -> None:
        team = config.load_team()
        doubao_cli = team["members"]["doubao"]["cli"]
        self.assertIn("deepseek-v3", doubao_cli["allowed_models"])
        self.assertNotIn("deepseek-r1-deprecated", doubao_cli["allowed_models"])
        for profile in ("code_review", "architecture", "technical_plan", "debug", "breakthrough"):
            self.assertEqual(doubao_cli["task_profiles"][profile]["model"], "deepseek-v3")
            self.assertEqual(doubao_cli["task_profiles"][profile]["effort"], "high")


class AutoCooldownCrossSessionTests(unittest.TestCase):
    def test_detect_and_extract_reset_at_variants(self) -> None:
        now = datetime.fromisoformat("2026-12-23T17:15:00+08:00")
        for sample in (
            '{"errors":["429 额度已用尽，请访问链接"]}',
            "You've hit your usage limit. Try again in 2 hours 15 minutes.",
            "HTTP 429 Too Many Requests: rate_limit_exceeded",
            "Error: insufficient balance on account",
            "请求失败：余额不足，请充值",
        ):
            with self.subTest(sample=sample):
                self.assertIsNotNone(quota.detect_quota_exhaustion(sample))
        self.assertIsNone(quota.detect_quota_exhaustion("SyntaxError: invalid syntax on line 42"))
        self.assertIsNone(quota.detect_quota_exhaustion("成员 codex 处于额度冷却期，预计 18:00 恢复"))

        rel = quota.extract_reset_at("Try again in 2 hours 15 minutes", now=now)
        self.assertEqual(rel, now + timedelta(hours=2, minutes=15))

        iso = quota.extract_reset_at("resets at 2026-12-23T19:30:00+08:00", now=now)
        self.assertEqual(iso, datetime.fromisoformat("2026-12-23T19:30:00+08:00"))

        fallback = quota.extract_reset_at("429 额度已用尽", now=now, default_minutes=60)
        self.assertEqual(fallback, now + timedelta(minutes=60))

    def test_session_a_429_auto_blocks_session_b_and_ok_output_never_false_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_patch = {
                "COWORK_QUOTA_FILE": str(tmp_path / "quota_cooldowns.json"),
                "COWORK_USAGE_FILE": str(tmp_path / "ledger.jsonl"),
                "COWORK_MONITOR_DIR": str(tmp_path / "monitor"),
                "COWORK_SESSIONS_FILE": str(tmp_path / "sessions.json"),
                "COWORK_TASK_SESSIONS_FILE": str(tmp_path / "task_sessions.json"),
            }
            with patch.dict(os.environ, env_patch):
                # 1. Session A hits 429 / usage limit on codex_ro -> auto-records cooldown
                failed_proc = subprocess.CompletedProcess(
                    args=["codex"],
                    returncode=1,
                    stdout="",
                    stderr="HTTP 429 Too Many Requests: You've hit your usage limit. Try again in 45 minutes.",
                )
                with (
                    patch.object(dispatch, "resolve_bin", return_value="/usr/local/bin/codex"),
                    patch.object(dispatch, "_run_command", return_value=failed_proc) as mock_run,
                ):
                    res_a = dispatch.dispatch_cli(
                        "codex_ro",
                        "请检查这段代码",
                        cwd=str(ROOT),
                        task_kind="code",
                        task_profile="code_review",
                        reviewer="deepseek",
                        main_cli="agy",
                        main_session_id="session-A",
                    )
                    self.assertIn("[ERROR]", res_a)
                    self.assertIn("auto-cooldown", res_a)
                    self.assertEqual(mock_run.call_count, 1)

                    # Session B immediately tries to dispatch codex_ro -> hard blocked before spawning!
                    res_b = dispatch.dispatch_cli(
                        "codex_ro",
                        "另一个会话任务",
                        cwd=str(ROOT),
                        task_kind="code",
                        task_profile="code_review",
                        reviewer="deepseek",
                        main_cli="pi",
                        main_session_id="session-B",
                    )
                    self.assertIn("[ERROR]", res_b)
                    self.assertIn("冷却", res_b)
                    self.assertEqual(mock_run.call_count, 1)

                # 2. Normal rc=0 output mentioning "429" and "usage limit" MUST NOT trigger cooldown
                ok_stdout = (
                    '{"type":"assistant","session_id":"db-ok-1","message":{"content":[{"type":"text","text":"Code handles 429 and usage limit properly."}]}}\n'
                    '{"type":"result","subtype":"success","is_error":false,"session_id":"db-ok-1","result":{"type":"text","content":"Code handles 429 and usage limit properly."}}\n'
                )
                ok_proc = subprocess.CompletedProcess(args=["doubao"], returncode=0, stdout=ok_stdout, stderr="")
                with (
                    patch.object(dispatch, "resolve_bin", return_value="/usr/local/bin/doubao"),
                    patch.object(dispatch, "_run_command", return_value=ok_proc) as mock_ok,
                ):
                    r1 = dispatch.dispatch_cli(
                        "doubao_ro",
                        "检查错误处理",
                        cwd=str(ROOT),
                        task_kind="code",
                        task_profile="code_review",
                        reviewer="codebuddy",
                        main_cli="agy",
                        main_session_id="session-A",
                    )
                    self.assertNotIn("[ERROR]", r1)
                    self.assertNotIn("doubao", quota.list_cooldowns(prune=False)["active"])
                    r2 = dispatch.dispatch_cli(
                        "doubao_ro",
                        "继续检查",
                        cwd=str(ROOT),
                        task_kind="code",
                        task_profile="code_review",
                        reviewer="codebuddy",
                        main_cli="pi",
                        main_session_id="session-B",
                    )
                    self.assertNotIn("[ERROR]", r2)
                    self.assertEqual(mock_ok.call_count, 2)


if __name__ == "__main__":
    unittest.main()
