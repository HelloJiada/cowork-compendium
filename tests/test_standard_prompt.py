"""Unit tests for Code-First standard complex-task prompt injection."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cowork import config, dispatch, mcp_server, quota, reviews
from tests._helpers import patch_unpaused_team


class StandardPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        patch_unpaused_team(self, headless=True, pm="deepseek")  # Codex is a worker in this scenario.
        self.team = config.load_team()
        self.cfg = self.team["dispatch_prompts"]["complex_task_prefix"]
        self.rw_prefix = self.cfg["read_write_prefix"]
        self.ro_prefix = self.cfg["read_only_prefix"]

    def test_team_json_defines_code_first_prompt_truth(self) -> None:
        self.assertIsInstance(self.cfg["enabled"], bool)
        self.assertEqual(
            set(self.cfg["members"]),
            {"agy_worker", "claude", "codex", "deepseek", "aws_quick", "grok", "doubao", "codebuddy"},
        )
        self.assertEqual(set(self.cfg["task_kinds"]), {"planning", "doc_review", "second_opinion"})
        for exempt_kind in ("deterministic", "research", "script", "code", "writing"):
            self.assertNotIn(exempt_kind, self.cfg["task_kinds"])

    def test_read_write_and_read_only_prefix_selection(self) -> None:
        # Write-capable members (including canonical "codex") get read_write_prefix on planning
        for member in ("claude", "claude_adb", "codex", "codex_rw"):
            out = dispatch.apply_standard_prompt(member, "规划重构方案", task_kind="planning", team=self.team)
            self.assertTrue(out.startswith(self.rw_prefix), f"{member} should get read_write_prefix")
            self.assertTrue(out.endswith("规划重构方案"))

        # code / script / writing are exempt from verbose prefix to save tokens
        for kind in ("code", "script", "writing"):
            self.assertEqual(
                dispatch.apply_standard_prompt("codex_rw", "重构派单模块", task_kind=kind, team=self.team),
                "重构派单模块",
            )

        # Read-only members always get read_only_prefix
        for member in ("codex_ro", "deepseek"):
            out = dispatch.apply_standard_prompt(member, "审查架构提案", task_kind="planning", team=self.team)
            self.assertTrue(out.startswith(self.ro_prefix), f"{member} should get read_only_prefix")
            self.assertIn("只读权限，严禁修改文件", out)

        # S1 fix: review kinds force read_only_prefix even for write-capable members
        for member in ("codex_rw", "claude", "claude_adb"):
            for kind in ("doc_review", "second_opinion"):
                out = dispatch.apply_standard_prompt(member, "审阅文档", task_kind=kind, team=self.team)
                self.assertTrue(out.startswith(self.ro_prefix), f"{member}/{kind} must get read_only_prefix")

    def test_exempt_kinds_members_probes_and_skip_flag(self) -> None:
        self.assertEqual(
            dispatch.apply_standard_prompt("claude", "run check", task_kind="deterministic", team=self.team),
            "run check",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("deepseek", "quick lookup", task_kind="research", team=self.team),
            "quick lookup",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("antigravity", "coord", task_kind="planning", team=self.team),
            "coord",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("codex_ro", "仅回复 GEMINI_BRIDGE_OK", task_kind="doc_review", team=self.team),
            "仅回复 GEMINI_BRIDGE_OK",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt(
                "claude", "重构派单模块", task_kind="code", skip_standard_prompt=True, team=self.team
            ),
            "重构派单模块",
        )

    def test_gemini_pi_member_prefix_is_injected_once(self) -> None:
        prefix = self.team["dispatch_prompts"]["member_prefixes"]["gemini_pi"]
        out = dispatch.apply_standard_prompt(
            "gemini_pi", "完成任务", task_kind="planning", team=self.team
        )
        self.assertTrue(out.startswith(prefix))
        self.assertTrue(out.endswith("完成任务"))
        twice = dispatch.apply_standard_prompt(
            "gemini_pi", out, task_kind="planning", team=self.team
        )
        self.assertEqual(twice, out)
        self.assertEqual(
            dispatch.apply_standard_prompt(
                "gemini_pi", "完成任务", task_kind="planning",
                skip_standard_prompt=True, team=self.team,
            ),
            "完成任务",
        )

    def test_idempotent_and_cross_mode_prefix_normalization(self) -> None:
        # Custom manual marker stays intact without double prefix
        already = (
            "基于实际证据，从专业角度来评价，用你自己的话重述你认为我的目标是什么，"
            "以及我试图解决的问题是什么，并且帮我解决我的问题。\n请评审以下方案"
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("codex_ro", already, task_kind="planning", team=self.team),
            already,
        )
        # Same-mode repeat is idempotent
        ro_once = dispatch.apply_standard_prompt("deepseek", "审阅第80章", task_kind="doc_review", team=self.team)
        ro_twice = dispatch.apply_standard_prompt("deepseek", ro_once, task_kind="doc_review", team=self.team)
        self.assertEqual(ro_once, ro_twice)

        # S2 fix: cross-mode reuse normalizes RO -> RW and RW -> RO
        ro_to_rw = dispatch.apply_standard_prompt("codex_rw", ro_once, task_kind="planning", team=self.team)
        self.assertTrue(ro_to_rw.startswith(self.rw_prefix))
        self.assertNotIn("只读权限，严禁修改文件", ro_to_rw)
        self.assertTrue(ro_to_rw.endswith("审阅第80章"))

        rw_to_ro = dispatch.apply_standard_prompt("codex_ro", ro_to_rw, task_kind="doc_review", team=self.team)
        self.assertTrue(rw_to_ro.startswith(self.ro_prefix))
        self.assertEqual(rw_to_ro, ro_once)

    def test_synthetic_disabled_and_malformed_config(self) -> None:
        disabled = copy.deepcopy(self.team)
        disabled["dispatch_prompts"]["complex_task_prefix"]["enabled"] = False
        self.assertEqual(
            dispatch.apply_standard_prompt("claude", "raw", task_kind="code", team=disabled),
            "raw",
        )

        # String "false" must not be treated as enabled True
        str_enabled = copy.deepcopy(self.team)
        str_enabled["dispatch_prompts"]["complex_task_prefix"]["enabled"] = "false"
        self.assertEqual(
            dispatch.apply_standard_prompt("claude", "raw", task_kind="code", team=str_enabled),
            "raw",
        )

        # Leading '-' prefix fails closed
        bad_prefix = copy.deepcopy(self.team)
        bad_prefix["dispatch_prompts"]["complex_task_prefix"]["read_only_prefix"] = "--bad\n"
        with self.assertRaises(ValueError):
            dispatch.apply_standard_prompt("codex_ro", "raw", task_kind="doc_review", team=bad_prefix)

        # load_team rejects malformed dispatch_prompts
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(bad_prefix, tmp, ensure_ascii=False)
            tmp_path = Path(tmp.name)
        try:
            with self.assertRaises(ValueError):
                config.load_team(tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_dispatch_cli_injects_prefix_and_preserves_security_and_sentinel(self) -> None:
        self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM="deepseek"))
        with patch.object(quota, "check_available"), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
             patch.object(dispatch.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "done"
            run.return_value.stderr = ""

            # Security check must still reject raw prompt starting with '-'
            bad = dispatch.dispatch_cli("codex_ro", "--malicious-flag", task_kind="doc_review", task_profile="doc_review")
            self.assertIn("[ERROR]", bad)
            self.assertFalse(run.called)

            # Complex task injects read_only_prefix for codex_ro
            ok = dispatch.dispatch_cli("codex_ro", "请审阅总纲", task_kind="planning", task_profile="requirements", terminal=False)
            self.assertEqual(ok, "done")
            sent_prompt = run.call_args.args[0][-1]
            self.assertTrue(sent_prompt.startswith(self.ro_prefix))
            self.assertTrue(sent_prompt.endswith("请审阅总纲"))

            # claude with add_dirs & allowed_tools preserves '--' sentinel right before injected prompt
            ok_claude = dispatch.dispatch_cli(
                "claude",
                "制定重构规划",
                reviewer="deepseek",
                task_kind="planning", task_profile="requirements",
                add_dirs=["/tmp"],
                allowed_tools=["Read"],
                terminal=False,
            )
            self.assertEqual(ok_claude, "done")
            argv = run.call_args.args[0]
            self.assertEqual(argv[-2], "--")
            self.assertTrue(argv[-1].startswith(self.rw_prefix))

            # skip_standard_prompt=True leaves prompt verbatim
            ok2 = dispatch.dispatch_cli(
                "codex_ro", "请审阅总纲", task_kind="planning", task_profile="requirements", skip_standard_prompt=True, terminal=False
            )
            self.assertEqual(ok2, "done")
            self.assertEqual(run.call_args.args[0][-1], "请审阅总纲")

    def test_dispatch_deepseek_injects_prefix_skip_and_probe_exempt(self) -> None:
        deepseek_final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "PASS"})
        with patch.object(quota, "check_available"), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/deepseek"), \
             patch.object(dispatch.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = deepseek_final + "\n"
            run.return_value.stderr = ""

            out = dispatch.dispatch_deepseek("审阅世界观提案", author="codex", task_kind="doc_review", task_profile="doc_review", terminal=False)
            self.assertEqual(out, "PASS")
            sent_input = run.call_args.kwargs["input"]
            self.assertTrue(sent_input.startswith(self.ro_prefix))
            self.assertTrue(sent_input.endswith("审阅世界观提案"))

            # skip_standard_prompt=True
            out_skip = dispatch.dispatch_deepseek(
                "审阅世界观提案", author="codex", task_kind="doc_review", task_profile="doc_review", skip_standard_prompt=True, terminal=False
            )
            self.assertEqual(out_skip, "PASS")
            self.assertEqual(run.call_args.kwargs["input"], "审阅世界观提案")

            # Exempt probe prompt
            out_probe = dispatch.dispatch_deepseek("仅回复 GEMINI_BRIDGE_OK", author="codex", task_kind="doc_review", task_profile="doc_review", terminal=False)
            self.assertEqual(out_probe, "PASS")
            self.assertEqual(run.call_args.kwargs["input"], "仅回复 GEMINI_BRIDGE_OK")

            # Brief file path expansion also gets read_only_prefix
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as tmp:
                tmp.write("# brief\n")
                brief_path = Path(tmp.name)
            try:
                out2 = dispatch.dispatch_deepseek(str(brief_path), author="codex", task_kind="doc_review", task_profile="doc_review", terminal=False)
                self.assertEqual(out2, "PASS")
                sent_brief = run.call_args.kwargs["input"]
                self.assertTrue(sent_brief.startswith(self.ro_prefix))
                self.assertIn(str(brief_path), sent_brief)
            finally:
                brief_path.unlink(missing_ok=True)

    def test_mcp_tools_forward_skip_standard_prompt(self) -> None:
        async def run_checks() -> None:
            with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as d_cli, \
                 patch.object(mcp_server._dispatch, "dispatch_deepseek", return_value="ok") as d_deepseek, \
                 patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j1"}) as s_job, \
                 patch.object(mcp_server._reviews, "start", return_value={"review_id": "r1"}) as s_rev:
                await mcp_server.dispatch_cli(
                    "codex_ro", "p", task_kind="doc_review", skip_standard_prompt=True
                )
                self.assertTrue(d_cli.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.dispatch_deepseek("t", author="codex", task_kind="doc_review", skip_standard_prompt=True)
                self.assertTrue(d_deepseek.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.start_cli_job(
                    "codex_ro", "p", task_kind="doc_review", skip_standard_prompt=True
                )
                self.assertTrue(s_job.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.start_deepseek_job("t", author="codex", task_kind="doc_review", skip_standard_prompt=True)
                self.assertTrue(s_job.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.start_codex_review(
                    "p", task_kind="doc_review", skip_standard_prompt=True
                )
                self.assertTrue(s_rev.call_args.kwargs["skip_standard_prompt"])

        asyncio.run(run_checks())


if __name__ == "__main__":
    unittest.main()
