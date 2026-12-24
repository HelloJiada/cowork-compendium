"""Unit tests for standalone AGY worker (agy_worker / agy_ro / agy_rw) and 4-model routing."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import budget, config, dashboard, dispatch, gate, sessions
from cowork.adapters.agy import AgyAdapter


class AgyWorkerSplitTests(unittest.TestCase):
    def test_agy_worker_config_and_four_model_tiers(self) -> None:
        team = config.load_team()
        self.assertIn("agy_worker", team["members"])
        entry = team["members"]["agy_worker"]
        self.assertEqual(entry["name"], "AGY")
        self.assertEqual(entry["family"], "gemini")
        cli_cfg = entry["cli"]
        self.assertEqual(cli_cfg["executable"], "agy")
        self.assertIn("agy_ro", cli_cfg["variants"])
        self.assertIn("agy_rw", cli_cfg["variants"])
        self.assertIn("--mode", cli_cfg["variants"]["agy_ro"])
        self.assertIn("plan", cli_cfg["variants"]["agy_ro"])
        self.assertIn("--sandbox", cli_cfg["variants"]["agy_ro"])
        # Verify antigravity Desktop App PM is cleanly separated from agy_worker CLI
        self.assertNotIn("cli", team["members"]["antigravity"])
        self.assertNotIn("pm", team)
        self.assertEqual(team["pm_by_main_cli"]["antigravity"], "antigravity")
        self.assertEqual(team["pm_by_main_cli"]["agy"], "agy_worker")
        self.assertEqual(team["policies"]["pm_direct_author_by_main_cli"], {})
        self.assertNotIn("antigravity", team["review_candidates"])
        self.assertIn("agy_worker", team["review_candidates"])

        # Verify all 4 Gemini tiers (Flash-Lite / Flash / Pro / Ultra) are routed by cost-performance
        profile_expectations = {
            "script": ("gemini-2.5-flash-lite-low", "low"),
            "extract": ("gemini-2.5-flash-lite-low", "low"),
            "development": ("gemini-2.5-flash-medium", "medium"),
            "research": ("gemini-2.5-flash-medium", "medium"),
            "code_review": ("gemini-2.5-pro-medium", "medium"),
            "cross_module": ("gemini-2.5-pro-high", "high"),
            "debug": ("gemini-2.5-ultra-medium", "medium"),
            "architecture": ("gemini-2.5-ultra-high", "high"),
        }
        for profile, (exp_model, exp_effort) in profile_expectations.items():
            cmd, meta = dispatch.build_cli_command(
                "agy_ro" if profile in ("research", "code_review") else "agy_rw",
                "TEST PROMPT",
                "/fake/agy",
                task_profile=profile,
                team=team,
            )
            self.assertEqual(meta["model"], exp_model, profile)
            self.assertEqual(meta["effective_effort"], exp_effort, profile)
            self.assertIn("--model", cmd)
            self.assertIn(exp_model, cmd)

    def test_pm_antigravity_can_dispatch_agy_worker_without_self_block_and_enforces_cross_family(self) -> None:
        team = config.load_team()
        # Antigravity PM dispatching agy_rw with cross-family reviewer deepseek MUST pass (returns None)
        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}):
            self.assertIsNone(
                dispatch.enforce_dispatch_gates(
                    "agy_rw",
                    reviewer="deepseek",
                    task_kind="code",
                    team=team,
                )
            )
            # Self-dispatching antigravity CLI MUST remain blocked even with fallback evidence
            with tempfile.TemporaryDirectory() as tmp:
                ev = Path(tmp) / "auth.md"
                ev.write_text("PM fallback", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "PM self-CLI dispatch is blocked"):
                    dispatch.enforce_dispatch_gates(
                        "antigravity",
                        reviewer="deepseek",
                        task_kind="code",
                        fallback_reason="quota_tight",
                        fallback_evidence=ev,
                        team=team,
                    )
            # Same-family review (agy_worker reviewing antigravity or vice-versa) MUST be rejected
            with self.assertRaisesRegex(ValueError, "same-family review forbidden"):
                gate.check_role("agy_worker", "antigravity", pm="antigravity")
            with tempfile.TemporaryDirectory() as tmp:
                ev = Path(tmp) / "auth2.md"
                ev.write_text("PM fallback", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "same-family review forbidden"):
                    gate.check_role(
                        "antigravity",
                        "agy_worker",
                        pm="antigravity",
                        fallback_reason="quota_tight",
                        fallback_evidence=ev,
                    )
            # Cross-family review (agy_worker reviewing deepseek) MUST pass
            self.assertTrue(gate.check_role("deepseek", "agy_worker", pm="antigravity")["ok"])

    def test_worker_mode_and_interactive_resume_flags(self) -> None:
        team = config.load_team()
        # Boolean --sandbox flag before --print MUST NOT be parsed as mode="--print"
        ro_spec = {"base_args": list(team["members"]["agy_worker"]["cli"]["variants"]["agy_ro"])}
        self.assertEqual(sessions.worker_mode("agy_ro", ro_spec), "read-only")
        self.assertEqual(sessions.worker_mode("agy_ro", {}), "read-only")
        self.assertEqual(sessions.worker_mode("agy_worker", {}), "read-only")
        rw_variant = list(team["members"]["agy_worker"]["cli"]["variants"]["agy_rw"])
        self.assertEqual(rw_variant, ["--mode", "auto", "--sandbox", "--print"])
        rw_spec = {"base_args": rw_variant}
        self.assertEqual(sessions.worker_mode("agy_rw", rw_spec), "workspace-write")
        self.assertEqual(sessions.worker_mode("agy_rw", {}), "workspace-write")

        adapter = AgyAdapter()
        ro_cmd = adapter.build_interactive_command(
            executable="agy",
            meta={"member": "agy_ro", "mode": "read-only", "model": "gemini-2.5-pro-medium", "effective_effort": "medium"},
            cwd="/tmp",
            session_id="sess-1",
            resume=True,
        )
        self.assertIn("--mode plan --sandbox", ro_cmd)
        self.assertIn("--resume sess-1", ro_cmd)

        rw_cmd = adapter.build_interactive_command(
            executable="agy",
            meta={"member": "agy_rw", "mode": "workspace-write", "model": "gemini-2.5-flash-medium", "effective_effort": "medium"},
            cwd="/tmp",
            session_id="sess-2",
            resume=True,
        )
        self.assertIn("--mode auto --sandbox", rw_cmd)
        self.assertIn("--resume sess-2", rw_cmd)

        # Fail-closed: bare agy_worker / agy_cli / empty meta MUST default to read-only plan+sandbox (never PM auto)
        for bare_meta in (
            {"member": "agy_worker", "model": "gemini-2.5-pro-medium"},
            {"worker": "agy_worker"},
            {"member": "agy_cli"},
            {"model": "gemini-2.5-flash-lite-low"},
        ):
            bare_cmd = adapter.build_interactive_command(
                executable="agy",
                meta=bare_meta,
                cwd="/tmp",
                session_id="sess-3",
                resume=True,
            )
            self.assertIn("--mode plan --sandbox", bare_cmd, bare_meta)
            self.assertNotIn("--mode auto", bare_cmd, bare_meta)

        # PM antigravity explicitly keeps --mode auto unless read-only is requested
        pm_cmd = adapter.build_interactive_command(
            executable="agy",
            meta={"member": "antigravity", "model": "gemini-2.5-ultra-medium"},
            cwd="/tmp",
            session_id="sess-4",
            resume=True,
        )
        self.assertIn("--mode auto", pm_cmd)

        # Member/mode conflicts MUST fail closed
        for bad_meta in (
            {"member": "agy_ro", "mode": "workspace-write"},
            {"member": "agy_worker", "mode": "workspace-write"},
            {"member": "agy_rw", "mode": "read-only"},
        ):
            with self.assertRaisesRegex(ValueError, "冲突"):
                adapter.build_interactive_command(
                    executable="agy",
                    meta=bad_meta,
                    cwd="/tmp",
                    session_id="sess-5",
                    resume=True,
                )

    def test_dashboard_shares_official_gemini_quota_without_double_counting_app_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_official = {
                "antigravity": {
                    "member": "antigravity",
                    "source": "official_cli",
                    "provider": "agy",
                    "remaining_ratio": 0.68,
                    "window_label": "Gemini 周余 68%",
                    "reset_at": "2026-12-29T02:32:17Z",
                }
            }
            with patch.dict(os.environ, {
                "COWORK_USAGE_FILE": str(root / "ledger.jsonl"),
                "COWORK_MONITOR_DIR": str(root / "monitor"),
                "COWORK_QUOTA_FILE": str(root / "quota.json"),
                "COWORK_SESSIONS_FILE": str(root / "sessions.json"),
                "COWORK_TASK_SESSIONS_FILE": str(root / "task_sessions.json"),
                "COWORK_ANTIGRAVITY_BRAIN_DIR": str(root / "empty-brain"),
            }), patch.object(dashboard.provider_quota, "get_cached_quotas", return_value=fake_official), \
                 patch.object(dashboard, "_antigravity_recent_usage_rows", return_value=[(1798090000.0, dashboard.budget.today(), 1000, 9000, 200)]):
                ov = dashboard.build_overview_payload()
            by_id = {m["id"]: m for m in ov["members"]}
            self.assertIn("antigravity", by_id)
            self.assertIn("agy_worker", by_id)
            self.assertEqual(by_id["agy_worker"]["name"], "AGY")
            # Official Gemini quota ring is shared
            self.assertAlmostEqual(by_id["agy_worker"]["quota"]["remaining_ratio"], 0.68)
            # App transcript calls stay on antigravity PM only, NOT double-counted on agy_worker
            self.assertEqual(by_id["antigravity"]["today"]["calls"], 1)
            self.assertEqual(by_id["agy_worker"]["today"]["calls"], 0)

    def test_agy_find_session_file_prefers_cli_dir_and_rejects_symlinks(self) -> None:
        adapter = AgyAdapter()
        sid = "sess-lookup-1"
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            cli_dir = fake_home / ".gemini" / "antigravity-cli" / "conversations"
            desktop_dir = fake_home / ".gemini" / "antigravity" / "conversations"
            cli_dir.mkdir(parents=True)
            desktop_dir.mkdir(parents=True)
            cli_db = cli_dir / f"{sid}.db"
            desktop_db = desktop_dir / f"{sid}.db"
            cli_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)
            desktop_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)

            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                # Prefer standalone CLI conversations directory
                self.assertEqual(adapter.find_session_file(sid), cli_db.resolve())

                # Fallback to desktop conversations directory when CLI DB is absent
                cli_db.unlink()
                self.assertEqual(adapter.find_session_file(sid), desktop_db.resolve())

                # Reject symlink targets in CLI dir even when pointing to a valid DB
                target_db = fake_home / "real.db"
                target_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)
                cli_db.symlink_to(target_db)
                self.assertEqual(adapter.find_session_file(sid), desktop_db.resolve())

                # Reject symlink target in desktop dir as well
                desktop_db.unlink()
                desktop_db.symlink_to(target_db)
                self.assertIsNone(adapter.find_session_file(sid))

    def test_parse_agy_output_detects_denied_actions_empty_response(self) -> None:
        denied_payload = json.dumps({
            "conversation_id": "conv-denied-1",
            "status": "SUCCESS",
            "response": "",
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        })
        parsed_denied = sessions.parse_agy_output(denied_payload)
        self.assertEqual(parsed_denied["session_id"], "conv-denied-1")
        self.assertIsNotNone(parsed_denied["error"])
        self.assertTrue(
            "Bash" in parsed_denied["error"] or "command" in parsed_denied["error"],
            parsed_denied["error"],
        )

        # Normal response with text and no denied_actions must return error=None
        ok_payload = json.dumps({
            "conversation_id": "conv-ok-1",
            "status": "SUCCESS",
            "response": "已完成检查",
        })
        parsed_ok = sessions.parse_agy_output(ok_payload)
        self.assertEqual(parsed_ok["session_id"], "conv-ok-1")
        self.assertEqual(parsed_ok["text"], "已完成检查")
        self.assertIsNone(parsed_ok["error"])

        # Non-empty text with denied_actions should NOT be treated as an aborted error
        partial_payload = json.dumps({
            "conversation_id": "conv-partial-1",
            "status": "SUCCESS",
            "response": "已跳过受限操作并完成说明",
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        })
        parsed_partial = sessions.parse_agy_output(partial_payload)
        self.assertIsNone(parsed_partial["error"])
        self.assertEqual(parsed_partial["text"], "已跳过受限操作并完成说明")

    def test_normalize_usage_parses_agy_top_level_cache_read_tokens(self) -> None:
        single = budget._normalize_usage({
            "input_tokens": 34269,
            "cache_read_tokens": 29268,
            "output_tokens": 290,
        })
        self.assertEqual(single["uncached_input_tokens"], 34269)
        self.assertEqual(single["cached_input_tokens"], 29268)
        self.assertEqual(single["input_tokens"], 63537)
        self.assertEqual(single["output_tokens"], 290)

        multi = budget._normalize_usage({
            "input_tokens": 68669,
            "cache_read_tokens": 269576,
            "output_tokens": 7243,
        })
        self.assertEqual(multi["uncached_input_tokens"], 68669)
        self.assertEqual(multi["cached_input_tokens"], 269576)
        self.assertEqual(multi["input_tokens"], 338245)
        self.assertEqual(multi["output_tokens"], 7243)

        openai_nested = budget._normalize_usage({
            "input_tokens": 100,
            "input_tokens_details": {"cache_read_tokens": 40},
        })
        self.assertEqual(openai_nested["input_tokens"], 100)
        self.assertEqual(openai_nested["uncached_input_tokens"], 60)
        self.assertEqual(openai_nested["cached_input_tokens"], 40)


if __name__ == "__main__":
    unittest.main()
