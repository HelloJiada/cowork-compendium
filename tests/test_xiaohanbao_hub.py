"""Integration tests for the Xiaohanbao (AWS Quick / quick protocol) hub member."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config, dispatch, gate, monitor, sessions
from cowork.adapters import get_adapter
from cowork.taxonomy import (
    MODEL_CAPABILITIES,
    get_model_capability,
    validate_model_capability,
)
from tests._helpers import patch_unpaused_team


class XiaohanbaoConfigAndGateTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="antigravity")

    def test_team_member_and_model_capabilities(self):
        team = config.load_team()
        member = team["members"]["xiaohanbao"]
        self.assertEqual(member["name"], "AWS Quick")
        self.assertEqual(member["aliases"], ["aws-quick"])
        self.assertEqual(member["family"], "aws_quick")
        self.assertEqual(
            member["channel"],
            "xiaohanbao CLI (ego-browser 静默驱动 AWS Quick 网页，Plus 试用额度)",
        )
        self.assertEqual(
            member["reviewer_families"], ["gemini", "gpt", "deepseek", "grok", "doubao", "tencent"]
        )
        cli = member["cli"]
        self.assertEqual(cli["executable"], "xiaohanbao")
        self.assertEqual(cli["default_path"], "~/.local/bin/xiaohanbao")
        self.assertEqual(cli["base_args"], [])
        self.assertTrue(cli["dynamic_model"])
        self.assertTrue(cli["dynamic_effort"])
        self.assertEqual(cli["default_model"], "quick-balanced")
        self.assertEqual(
            cli["allowed_models"], ["quick-fast", "quick-balanced", "quick-smart"]
        )
        self.assertEqual(cli["model_flag"], "--mode")
        self.assertEqual(cli["effort_flag"], "--thinking")
        self.assertEqual(cli["effort_levels"], ["off", "low", "medium", "high"])
        self.assertEqual(cli["worker_effort_levels"], ["off", "low", "medium", "high"])
        self.assertEqual(cli["default_effort"], "medium")
        self.assertTrue(cli["always_emit_defaults"])
        self.assertEqual(cli["session_binding"], {"protocol": "quick"})
        self.assertEqual(
            cli["pm_recommendation"], {"model": "quick-smart", "effort": "high"}
        )
        self.assertEqual(len(cli["task_profiles"]), 24)
        self.assertIsNone(cli["task_profiles"]["local"]["model"])
        self.assertIsNone(cli["task_profiles"]["local"]["effort"])
        for key in ("copy", "extract", "classify", "organize", "screenshot"):
            self.assertEqual(cli["task_profiles"][key]["model"], "quick-fast")
            self.assertIsNone(cli["task_profiles"][key]["effort"])
        for key in ("architecture", "breakthrough", "core_review", "decision"):
            self.assertEqual(cli["task_profiles"][key]["model"], "quick-smart")
            self.assertEqual(cli["task_profiles"][key]["effort"], "high")
        self.assertEqual(
            cli["model_by_task_kind"],
            {
                "research": "quick-balanced",
                "planning": "quick-smart",
                "writing": "quick-balanced",
                "novel_writing": "quick-smart",
                "doc_review": "quick-smart",
                "second_opinion": "quick-smart",
            },
        )
        self.assertEqual(
            cli["effort_by_task_kind"],
            {
                "research": "low",
                "planning": "medium",
                "writing": "low",
                "novel_writing": "medium",
                "doc_review": "medium",
                "second_opinion": "medium",
            },
        )
        self.assertIn("xiaohanbao", team["review_candidates"])
        self.assertIn("aws_quick", team["members"]["xiaolongbao"]["reviewer_families"])
        for kind in ("research", "planning", "writing", "novel_writing", "doc_review", "second_opinion"):
            self.assertIn("xiaohanbao", team["channel_routing"][kind])
        self.assertEqual(team["channel_routing"]["code"], ["xiaolongbao", "doubao_rw", "grok_rw", "deepseek_rw", "codebuddy_rw"])
        self.assertEqual(team["channel_routing"]["script"], ["codebuddy_rw", "doubao_rw", "xiaolongbao", "grok_rw", "deepseek_rw"])

        self.assertTrue({"quick-fast", "quick-balanced", "quick-smart"} <= set(MODEL_CAPABILITIES))
        fast = get_model_capability("quick-fast")
        self.assertFalse(fast.reasoning)
        self.assertEqual(fast.supported_effort_levels, ())
        self.assertEqual(fast.context_window, 200000)
        self.assertIsNone(fast.max_output_tokens)
        self.assertEqual(
            fast.supported_task_kinds,
            frozenset({"research", "planning", "writing", "novel_writing", "doc_review", "second_opinion"}),
        )
        self.assertNotIn("code", fast.supported_task_kinds)
        self.assertNotIn("script", fast.supported_task_kinds)
        for model_id in ("quick-balanced", "quick-smart"):
            cap = get_model_capability(model_id)
            self.assertTrue(cap.reasoning)
            self.assertEqual(cap.supported_effort_levels, ("off", "low", "medium", "high"))
            self.assertEqual(cap.context_window, 200000)
            self.assertNotIn("code", cap.supported_task_kinds)
        self.assertEqual(
            get_model_capability("quick-fast").label,
            "AWS Quick Fast（轻量）",
        )
        self.assertEqual(
            get_model_capability("quick-balanced").label,
            "AWS Quick Balanced（均衡）",
        )
        self.assertEqual(
            get_model_capability("quick-smart").label,
            "AWS Quick Smart（深度）",
        )

    def test_cross_family_reviews_and_self_review_rejection(self):
        for other in ("xiaolongbao", "codex", "deepseek"):
            with self.subTest(author="xiaohanbao", reviewer=other):
                result = gate.check_role("xiaohanbao", other)
                self.assertTrue(result["ok"])
                self.assertEqual(result["author"], "xiaohanbao")
                self.assertEqual(result["reviewer"], other)
            with self.subTest(author=other, reviewer="xiaohanbao"):
                result = gate.check_role(other, "xiaohanbao")
                self.assertTrue(result["ok"])
                self.assertEqual(result["author"], other)
                self.assertEqual(result["reviewer"], "xiaohanbao")
        with self.assertRaisesRegex(ValueError, "author and reviewer must differ"):
            gate.check_role("xiaohanbao", "xiaohanbao")
        with self.assertRaises(ValueError):
            gate.check_role("xiaohanbao", "aws-quick")

    def test_xiaohanbao_rejects_code_and_script_tasks(self):
        self.assertEqual(config.resolve_member_id("aws-quick"), "xiaohanbao")
        self.assertEqual(
            sessions.protocol_for(dispatch._cli_specs()["xiaohanbao"]), "quick"
        )
        for task_kind, profile in (("code", "development"), ("script", "script")):
            with self.subTest(task_kind=task_kind):
                with self.assertRaisesRegex(ValueError, "不支持任务类型"):
                    dispatch.validate_cli_dispatch(
                        "xiaohanbao", "写代码", task_kind=task_kind, task_profile=profile,
                        reviewer="deepseek", main_cli="codex", main_session_id="xhb-main",
                    )
                with self.assertRaisesRegex(ValueError, "不支持任务类型"):
                    validate_model_capability("quick-balanced", task_kind=task_kind)
        result = dispatch.dispatch_cli(
            "xiaohanbao", "写代码", task_kind="code", task_profile="development",
            reviewer="deepseek", main_cli="codex", main_session_id="xhb-main",
        )
        self.assertTrue(result.startswith("[ERROR]"))
        self.assertIn("不支持任务类型", result)


class XiaohanbaoAdapterTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.team = config.load_team()
        self.cli_cfg = self.team["members"]["xiaohanbao"]["cli"]

    def build(self, prompt="prompt", **kwargs):
        return dispatch.build_cli_command(
            "xiaohanbao", prompt, "/fake/xiaohanbao",
            team=self.team, _specs=dispatch._cli_specs(self.team), **kwargs,
        )

    def test_mode_mapping_and_quick_fast_skips_thinking(self):
        cases = (
            ("copy", "research", "fast", None),
            ("research", "research", "balanced", "low"),
            ("architecture", "planning", "smart", "high"),
        )
        for profile, task_kind, mode, thinking in cases:
            with self.subTest(profile=profile, task_kind=task_kind):
                command, meta = self.build(
                    task_kind=task_kind, task_profile=profile,
                )
                self.assertEqual(command[-1], "prompt")
                self.assertEqual(command[0], "/fake/xiaohanbao")
                self.assertEqual(command[command.index("--mode") + 1], mode)
                self.assertEqual(command.count("--json"), 1)
                if thinking is None:
                    self.assertNotIn("--thinking", command)
                    self.assertEqual(meta["effort"], "unsupported")
                    self.assertIsNone(meta["effective_effort"])
                else:
                    self.assertEqual(command[command.index("--thinking") + 1], thinking)
                    self.assertEqual(meta["effective_effort"], thinking)
        adapter = get_adapter("quick")
        for model_id, mode in (
            ("quick-fast", "fast"),
            ("quick-balanced", "balanced"),
            ("quick-smart", "smart"),
        ):
            with self.subTest(model=model_id):
                command = adapter.assemble_command(
                    executable="/fake/xiaohanbao",
                    base_args=[],
                    flags=["--mode", model_id],
                    session_flags=[],
                    prompt="prompt",
                )
                self.assertEqual(command, ["/fake/xiaohanbao", "--mode", mode, "--json", "prompt"])

    def test_quick_fast_explicit_thinking_raises(self):
        cli_cfg = dict(self.cli_cfg)
        cli_cfg.pop("task_profiles", None)
        spec = {
            "member_id": "xiaohanbao",
            "base_args": [],
            "cli_cfg": cli_cfg,
        }
        with self.assertRaisesRegex(ValueError, "quick-fast 不支持指定 thinking"):
            get_adapter("quick").build_headless_command(
                "xiaohanbao", "prompt", "/fake/xiaohanbao",
                model="quick-fast", effort="low", spec=spec,
            )
        with self.assertRaises(ValueError):
            self.build(task_kind="research", task_profile="copy", effort="low")

    def test_resume_conversation_id_and_session_flags(self):
        command, _ = self.build(
            task_kind="research", task_profile="research",
            session={"protocol": "quick", "resume_session_id": "conv-resume-123"},
        )
        self.assertEqual(command[command.index("--conversation-id") + 1], "conv-resume-123")
        self.assertEqual(command.count("--json"), 1)
        self.assertEqual(command[-1], "prompt")
        self.assertNotIn("--conversation-id", self.build(task_kind="research", task_profile="research")[0])
        with self.assertRaises(ValueError):
            self.build(
                task_kind="research", task_profile="research",
                session={"protocol": "quick", "resume_session_id": "bad/id"},
            )
        self.assertIsNone(get_adapter("quick").find_session_file("conv-1"))
        with self.assertRaisesRegex(ValueError, "无需本地会话文件"):
            get_adapter("quick").find_resume_file("conv-1")

    def test_terminal_true_is_rejected_cleanly(self):
        with self.assertRaisesRegex(ValueError, "旧交互式终端自动打字派单模式已移除"):
            dispatch.validate_cli_dispatch(
                "xiaohanbao", "prompt", task_kind="research", task_profile="research",
                terminal=True, reviewer="deepseek", main_cli="codex", main_session_id="xhb-main",
            )
        with patch.object(dispatch, "resolve_bin") as resolve:
            result = dispatch.dispatch_cli(
                "xiaohanbao", "prompt", task_kind="research", task_profile="research",
                terminal=True, reviewer="deepseek", main_cli="codex", main_session_id="xhb-main",
            )
        self.assertTrue(result.startswith("[ERROR]"))
        self.assertIn("manage.py resume", result)
        resolve.assert_not_called()
        with self.assertRaisesRegex(ValueError, "仅支持原生非交互流"):
            get_adapter("quick").build_interactive_command(
                executable="/fake/xiaohanbao", meta={}, cwd="/tmp",
                session_id="conv-1",
            )

    def test_parse_quick_output_success_failure_and_auth_blocked(self):
        success = "\n".join([
            "noise",
            json.dumps({"ok": False, "status": "progress"}),
            json.dumps({
                "ok": True,
                "status": "ok",
                "text": "  回答内容 \n",
                "conversation_id": "conv-abc-123",
            }),
        ])
        parsed = sessions.parse_quick_output(success)
        self.assertEqual(parsed["session_id"], "conv-abc-123")
        self.assertEqual(parsed["text"], "回答内容")
        self.assertIsNone(parsed["error"])

        failed = json.dumps({
            "ok": False,
            "status": "timeout",
            "error": "browser process timed out",
            "conversation_id": "conv-timeout-1",
            "text": None,
        })
        parsed = sessions.parse_quick_output(failed)
        self.assertEqual(parsed["session_id"], "conv-timeout-1")
        self.assertEqual(parsed["error"], "timeout: browser process timed out")

        blocked = json.dumps({
            "ok": False,
            "status": "auth_blocked",
            "conversation_id": None,
            "text": None,
        })
        parsed = sessions.parse_quick_output(blocked)
        self.assertIn("auth_blocked", parsed["error"])
        self.assertIsNone(parsed["session_id"])
        captcha = json.dumps({"ok": False, "status": "captcha_blocked"})
        self.assertIn("captcha_blocked", sessions.parse_quick_output(captcha)["error"])
        empty = sessions.parse_quick_output("not json")
        self.assertIsNotNone(empty["error"])

        adapter = get_adapter("quick")
        self.assertEqual(
            adapter.parse_headless_output(success, sessions=sessions),
            sessions.parse_quick_output(success),
        )

    def test_monitor_quick_summary_and_session(self):
        summary, session_id = monitor.summarize_stream_line(
            "xiaohanbao",
            json.dumps({
                "ok": True,
                "status": "ok",
                "text": "AWS Quick completed",
                "conversation_id": "conv-monitor-1",
            }),
        )
        self.assertIn("AWS Quick completed", summary or "")
        self.assertEqual(session_id, "conv-monitor-1")
        summary, session_id = monitor.summarize_stream_line(
            "quick",
            json.dumps({"ok": False, "status": "auth_blocked", "conversation_id": None}),
        )
        self.assertIn("auth_blocked", summary or "")


class XiaohanbaoDispatchResumeTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = str(Path(self.tmp.name).resolve())

    def test_dispatch_persists_conversation_and_resumes_same_task(self):
        commands = []

        def fake_run(command, **kwargs):
            commands.append(list(command))
            text = "首轮结论" if len(commands) == 1 else "续接结论"
            stdout = json.dumps({
                "ok": True,
                "status": "ok",
                "text": text,
                "conversation_id": "conv-e2e-123",
            }) + "\n"
            return subprocess.CompletedProcess(command, 0, stdout, "")

        options = dict(
            cwd=self.cwd,
            reviewer="deepseek",
            task_kind="research",
            task_profile="research",
            task_id="xhb-task-1",
            terminal=False,
            main_cli="codex",
            main_session_id="xhb-main-1",
        )
        with patch.object(dispatch, "resolve_bin", return_value="/fake/xiaohanbao"), \
             patch.object(dispatch.subprocess, "run", side_effect=fake_run) as run:
            first = dispatch.dispatch_cli("xiaohanbao", "第一轮调研", **options)
            second = dispatch.dispatch_cli("xiaohanbao", "第二轮续接", **options)

        self.assertEqual(run.call_count, 2)
        self.assertIn("首轮结论", first)
        self.assertIn("[session_id: conv-e2e-123]", first)
        self.assertIn("续接结论", second)
        self.assertIn("[session_id: conv-e2e-123]", second)

        first_cmd, second_cmd = commands
        self.assertEqual(first_cmd[0], "/fake/xiaohanbao")
        self.assertEqual(first_cmd[first_cmd.index("--mode") + 1], "balanced")
        self.assertEqual(first_cmd[first_cmd.index("--thinking") + 1], "low")
        self.assertEqual(first_cmd.count("--json"), 1)
        self.assertNotIn("--conversation-id", first_cmd)
        self.assertEqual(first_cmd[-1], "第一轮调研")

        self.assertEqual(second_cmd[second_cmd.index("--mode") + 1], "balanced")
        self.assertEqual(second_cmd[second_cmd.index("--thinking") + 1], "low")
        self.assertEqual(second_cmd[second_cmd.index("--conversation-id") + 1], "conv-e2e-123")
        self.assertEqual(second_cmd.count("--json"), 1)
        self.assertEqual(second_cmd[-1], "第二轮续接")

        record = sessions.get_task_session("xhb-task-1", worker="xiaohanbao")
        self.assertIsNotNone(record)
        self.assertEqual(record["protocol"], "quick")
        self.assertEqual(record["session_id"], "conv-e2e-123")
        self.assertEqual(record["model"], "quick-balanced")
        self.assertEqual(record["effort"], "low")
        self.assertEqual(record["worker_member"], "xiaohanbao")

    def test_dispatch_xiaohanbao_passes_attach_flags_and_rejects_other_members(self):
        commands = []

        def fake_run(command, **kwargs):
            commands.append(list(command))
            stdout = json.dumps({
                "ok": True,
                "status": "ok",
                "text": "已读取附件并给出结论",
                "conversation_id": "conv-attach-1",
            }) + "\n"
            return subprocess.CompletedProcess(command, 0, stdout, "")

        file_a = Path(self.cwd) / "demo.py"
        file_a.write_text("print(1)\n", encoding="utf-8")
        dir_b = Path(self.cwd) / "pkg"
        dir_b.mkdir()
        (dir_b / "mod.py").write_text("x = 2\n", encoding="utf-8")

        with patch.object(dispatch, "resolve_bin", return_value="/fake/xiaohanbao"), \
             patch.object(dispatch.subprocess, "run", side_effect=fake_run) as run:
            reply = dispatch.dispatch_cli(
                "xiaohanbao",
                "请分析这两个附件",
                cwd=self.cwd,
                reviewer="deepseek",
                task_kind="research",
                task_profile="research",
                task_id="xhb-attach-1",
                terminal=False,
                main_cli="codex",
                main_session_id="xhb-main-attach",
                attach_paths=[str(file_a), dir_b],
            )

        self.assertEqual(run.call_count, 1)
        self.assertIn("已读取附件并给出结论", reply)
        cmd = commands[0]
        attach_pairs = [
            cmd[idx + 1]
            for idx, tok in enumerate(cmd)
            if tok == "--attach" and idx + 1 < len(cmd)
        ]
        self.assertEqual(attach_pairs, [str(file_a), str(dir_b)])
        self.assertEqual(cmd[-1], "请分析这两个附件")

        # String instead of sequence should be rejected
        with self.assertRaisesRegex(ValueError, "attach_paths 必须是路径序列"):
            dispatch.validate_cli_dispatch(
                "xiaohanbao",
                "请分析",
                task_kind="research",
                task_profile="research",
                reviewer="deepseek",
                main_cli="codex",
                main_session_id="xhb-main-attach",
                attach_paths=str(file_a),
            )

        # Non-quick members must reject attach_paths cleanly
        for other_member, extra in (
            ("codex_ro", {"reviewer": "deepseek", "task_kind": "research", "task_profile": "research"}),
            ("xiaolongbao", {"reviewer": "deepseek", "task_kind": "research", "task_profile": "research", "task_id": "xlb-attach-1"}),
            ("deepseek_ro", {"reviewer": "xiaolongbao", "task_kind": "research", "task_profile": "research"}),
        ):
            with self.subTest(member=other_member):
                with self.assertRaisesRegex(ValueError, "不支持 attach_paths"):
                    dispatch.validate_cli_dispatch(
                        other_member,
                        "请分析附件",
                        main_cli="antigravity",
                        main_session_id="ag-main-attach",
                        attach_paths=[str(file_a)],
                        **extra,
                    )
                err_reply = dispatch.dispatch_cli(
                    other_member,
                    "请分析附件",
                    cwd=self.cwd,
                    main_cli="antigravity",
                    main_session_id="ag-main-attach",
                    attach_paths=[str(file_a)],
                    **extra,
                )
                self.assertTrue(err_reply.startswith("[ERROR]"))
                self.assertIn("不支持 attach_paths", err_reply)


if __name__ == "__main__":
    unittest.main()
