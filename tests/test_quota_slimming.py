"""Tests for quota-saving slimming features (spill-to-disk, PM self-CLI block, routing, pack-context)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cowork import cli, config, dispatch, gate, quota
from tests._helpers import patch_unpaused_team


class QuotaSlimmingTests(unittest.TestCase):
    def setUp(self) -> None:
        patch_unpaused_team(self, headless=True, pm="deepseek")  # Codex is a worker in this scenario.

    def test_spill_long_output_persists_full_text_and_returns_compact_summary(self) -> None:
        long_text = "LINE-" + ("A" * 3000) + "-END"
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            with patch.object(quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=long_text, stderr="")):
                summary = dispatch.dispatch_cli(
                    "codex_rw", "refactor", reviewer="deepseek", task_kind="code", task_profile="development",
                    max_return_chars=600, log_dir=log_dir, terminal=False,
                )
            self.assertLessEqual(len(summary), 600)
            self.assertIn("[已截断：原始输出共", summary)
            logs = list(log_dir.glob("dispatch-codex_rw-*.log"))
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].read_text(encoding="utf-8"), long_text)

            # max_return_chars=0 disables truncation and writes no spill file
            log_dir2 = Path(tmp) / "logs2"
            with patch.object(quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=long_text, stderr="")):
                full = dispatch.dispatch_cli(
                    "codex_rw", "refactor", reviewer="deepseek", task_kind="code", task_profile="development",
                    max_return_chars=0, log_dir=log_dir2, terminal=False,
                )
            self.assertEqual(full, long_text)
            self.assertFalse(log_dir2.exists())

            # Small max_return_chars must still strictly obey len(summary) <= max_chars
            log_dir3 = Path(tmp) / "logs3"
            for small_limit in (300, 150, 40):
                small_out = dispatch._spill_long_output(long_text, label="tiny", max_chars=small_limit, log_dir=log_dir3)
                self.assertLessEqual(len(small_out), small_limit)

    def test_deepseek_long_output_spills_to_disk(self) -> None:
        long_text = "DeepSeek-" + ("B" * 2500) + "-TAIL"
        final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": long_text})
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "deepseek_logs"
            with patch.object(quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=final, stderr="")):
                summary = dispatch.dispatch_deepseek(
                    "review", author="codex", task_kind="code", task_profile="development",
                    max_return_chars=700, log_dir=log_dir, terminal=False,
                )
            self.assertLessEqual(len(summary), 700)
            self.assertIn("[已截断：原始输出共", summary)
            logs = list(log_dir.glob("dispatch-deepseek-*.log"))
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].read_text(encoding="utf-8"), long_text)

    def test_pm_self_cli_dispatch_blocked_by_default_but_role_gate_remains_valid(self) -> None:
        self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM="antigravity"))
        with tempfile.TemporaryDirectory() as tmp:
            ev = Path(tmp) / "auth.md"
            ev.write_text("Maintainer authorized", encoding="utf-8")
            # Current-session PM authoring via check_role still succeeds
            role = gate.check_role("antigravity", "deepseek", fallback_reason="quota_tight", fallback_evidence=ev)
            self.assertTrue(role["ok"])
            # Spawning agy --print subprocess is blocked unless allow_self_cli=True
            with patch.object(dispatch, "resolve_bin", return_value="/fake/agy"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="ok")) as run:
                blocked = dispatch.dispatch_cli(
                    "antigravity", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="quota_tight", fallback_evidence=ev, terminal=False,
                )
                self.assertIn("PM self-CLI dispatch is blocked", blocked)
                run.assert_not_called()
                allowed = dispatch.dispatch_cli(
                    "antigravity", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="quota_tight", fallback_evidence=ev,
                    allow_self_cli=True, terminal=False,
                )
                self.assertEqual(allowed, "ok")
                run.assert_called_once()

    def test_team_config_schema_validates_new_quota_fields(self) -> None:
        team = config.load_team()
        self.assertTrue(team["policies"]["block_pm_self_cli_dispatch"])
        self.assertEqual(team["dispatch_limits"]["max_return_chars"], 1500)
        self.assertEqual(
            team["channel_routing"]["research"],
            ["xiaolongbao", "xiaohanbao", "doubao_ro", "grok_ro", "codebuddy_ro", "deepseek_ro"],
        )
        self.assertEqual(
            team["channel_routing"]["doc_review"],
            ["xiaohanbao", "doubao_ro", "grok_ro", "deepseek_ro", "codex_ro"],
        )
        self.assertEqual(team["channel_routing"]["deterministic"], ["local_script"])
        team_low = copy.deepcopy(team)
        for mid in ("deepseek", "codex"):
            team_low["members"][mid]["quota_status"] = "low"
            team_low["members"][mid]["quota_note"] = "测试低额度"
        with patch.object(config, "load_team", return_value=team_low), \
             patch.object(cli, "load_team", return_value=team_low), \
             patch.object(quota, "load_team", return_value=team_low):
            st = cli.status(main_cli="agy", main_session_id="quota-test")
            self.assertIn("deepseek", st["low_quota_members"])
            self.assertIn("codex", st["low_quota_members"])
            self.assertTrue(st["pm_direct_author_enabled"])
            self.assertFalse(cli.status(main_cli="codex", main_session_id="quota-test")["pm_direct_author_enabled"])

        with tempfile.TemporaryDirectory() as tmp:
            for idx, mutate in enumerate([
                lambda d: d["policies"].__setitem__("block_pm_self_cli_dispatch", "yes"),
                lambda d: d["dispatch_limits"].__setitem__("max_return_chars", -1),
                lambda d: d["channel_routing"].__setitem__("unknown_kind", ["deepseek"]),
                lambda d: d["members"]["deepseek"].__setitem__("quota_status", "empty"),
                lambda d: (
                    d["members"]["grok"].__setitem__("quota_status", "normal"),
                    d["members"]["grok"].__setitem__("quota_note", "should fail"),
                ),
                lambda d: d["policies"]["pm_direct_author_by_main_cli"].__setitem__("codex", "antigravity"),
                lambda d: d["policies"].__setitem__("fix_on_error", "yes"),
                lambda d: d["policies"].__setitem__("skip_member_only_when", ["timeout"]),
                lambda d: d["policies"].__setitem__("skip_member_only_when", ["low_quota"]),
            ]):
                bad = copy.deepcopy(team)
                mutate(bad)
                p = Path(tmp) / f"bad_{idx}.json"
                p.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    config.load_team(p)

    def test_pack_context_slices_truncates_writes_and_rejects_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo"
            ws.mkdir()
            sample = ws / "app.py"
            sample.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 51)) + "\n", encoding="utf-8")
            out_file = ws / "brief.md"

            res = cli.pack_context(
                goal="仅修复 app.py 第 10-15 行",
                files=["app.py:10-15"],
                max_chars=2000,
                out=out_file,
                root=ws,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["truncated"])
            self.assertEqual(res["files"], ["app.py:10-15"])
            text = out_file.read_text(encoding="utf-8")
            self.assertIn("10: line_10 = 10", text)
            self.assertIn("15: line_15 = 15", text)
            self.assertNotIn("16: line_16 = 16", text)
            self.assertIn("严禁全仓扫描无关文件", text)

            # Truncation preserves scope constraint and reports omitted_files accurately
            sample2 = ws / "extra.py"
            sample2.write_text("\n".join(f"extra_{i} = {i}" for i in range(1, 51)) + "\n", encoding="utf-8")
            short = cli.pack_context(
                goal="截断测试",
                files=["app.py:1-50", "extra.py:1-50"],
                max_chars=500,
                root=ws,
            )
            self.assertTrue(short["truncated"])
            self.assertLessEqual(short["chars"], 500)
            self.assertIn("严禁全仓扫描无关文件", short["content"])
            self.assertEqual(short["files"], ["app.py:1-50"])
            self.assertEqual(short["omitted_files"], ["extra.py:1-50"])

            # Path traversal rejected
            with self.assertRaisesRegex(ValueError, "超出工作区范围"):
                cli.pack_context(files=["../outside.txt"], root=ws)

            # CLI entrypoint works end-to-end
            proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "manage.py"), "pack-context",
                 "--goal", "smoke", "--files", "config/team.json:1-5", "--json"],
                cwd=ROOT, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["files"], ["config/team.json:1-5"])

    def test_pre_generation_short_output_protocol_and_dispatch_pack_context_loop(self) -> None:
        import asyncio
        from cowork import mcp_server

        team = config.load_team()
        prefix_cfg = team["dispatch_prompts"]["complex_task_prefix"]
        self.assertIn("600 字内", prefix_cfg["read_only_prefix"])
        self.assertIn("APPROVE", prefix_cfg["read_only_prefix"])
        self.assertIn("600 字内", prefix_cfg["read_write_prefix"])
        self.assertIn("严禁全仓扫描无关文件", prefix_cfg["read_write_prefix"])

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "demo.py"
            target.write_text("line1 = 1\nline2 = 2\nline3 = 3\n", encoding="utf-8")

            with patch.object(quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="APPROVE", stderr="")) as run:
                out = dispatch.dispatch_cli(
                    "codex_ro",
                    "仅核查 demo.py 第 1-2 行",
                    cwd=str(ws),
                    task_kind="doc_review", task_profile="doc_review",
                    context_files=["demo.py:1-2"],
                    terminal=False,
                )
                self.assertEqual(out, "APPROVE")
                sent = run.call_args.args[0][-1]
                self.assertIn("1: line1 = 1", sent)
                self.assertIn("2: line2 = 2", sent)
                self.assertNotIn("3: line3 = 3", sent)
                self.assertIn("总长<=600字", sent)

                bad = dispatch.dispatch_cli(
                    "codex_ro",
                    "bad",
                    cwd=str(ws),
                    task_kind="doc_review", task_profile="doc_review",
                    context_files="demo.py",  # type: ignore[arg-type]
                )
                self.assertIn("[ERROR]", bad)

            deepseek_final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "APPROVE"})
            with patch.object(quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=deepseek_final, stderr="")) as run:
                out_deepseek = dispatch.dispatch_deepseek(
                    "仅核查 demo.py 第 2-3 行",
                    cwd=str(ws),
                    author="codex",
                    task_kind="doc_review", task_profile="doc_review",
                    context_files=["demo.py:2-3"],
                    terminal=False,
                )
                self.assertEqual(out_deepseek, "APPROVE")
                sent_deepseek = run.call_args.kwargs["input"]
                self.assertIn("2: line2 = 2", sent_deepseek)
                self.assertIn("3: line3 = 3", sent_deepseek)
                self.assertNotIn("1: line1 = 1", sent_deepseek)
                self.assertIn("总长<=600字", sent_deepseek)

        async def verify_mcp_forwarding() -> None:
            with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as d_cli, \
                 patch.object(mcp_server._dispatch, "dispatch_deepseek", return_value="ok") as d_deepseek, \
                 patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j1"}) as s_job, \
                 patch.object(mcp_server._reviews, "start", return_value={"review_id": "r1"}) as s_rev:
                await mcp_server.dispatch_cli("codex_ro", "p", task_kind="doc_review", context_files=["a.py:1-5"], include_diff=True)
                self.assertEqual(d_cli.call_args.kwargs["context_files"], ["a.py:1-5"])
                self.assertTrue(d_cli.call_args.kwargs["include_diff"])

                await mcp_server.dispatch_deepseek("t", author="codex", task_kind="doc_review", context_files=["a.py:1-5"])
                self.assertEqual(d_deepseek.call_args.kwargs["context_files"], ["a.py:1-5"])

                await mcp_server.start_cli_job("codex_ro", "p", task_kind="doc_review", context_files=["a.py:1-5"])
                self.assertEqual(s_job.call_args.kwargs["context_files"], ["a.py:1-5"])

                await mcp_server.start_deepseek_job("t", author="codex", task_kind="doc_review", include_diff=True)
                self.assertTrue(s_job.call_args.kwargs["include_diff"])

                await mcp_server.start_codex_review("p", task_kind="doc_review", context_files=["a.py:1-5"], include_diff=True)
                self.assertEqual(s_rev.call_args.kwargs["context_files"], ["a.py:1-5"])
                self.assertTrue(s_rev.call_args.kwargs["include_diff"])

        asyncio.run(verify_mcp_forwarding())


if __name__ == "__main__":
    unittest.main()
