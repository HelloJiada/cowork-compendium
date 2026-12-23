"""Production-default dispatch gates, independent of the headless protocol fixture."""

import os
from pathlib import Path
import sys
import unittest
import json
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cowork import budget, config, dispatch, reviews
from tests._helpers import patch_unpaused_team


class DispatchGovernanceTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM="antigravity"))
        self.team = config.load_team()
        self.enterContext(patch.object(dispatch, "load_team", return_value=self.team))
        self.resolve = self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/bin"))
        self.spawn = self.enterContext(patch.object(reviews, "_spawn_job", return_value=("unexpected", None)))

    def assert_rejected(self):
        self.resolve.assert_not_called()
        self.spawn.assert_not_called()
        self.assertEqual(budget.summarize()["totals"]["calls"], 0)

    def test_missing_profile_is_rejected_before_adaptive_routing(self):
        self.assertFalse(hasattr(dispatch, "_adaptive_effort"))
        for member in ("codex_ro", "codex_rw", "claude_adb", "xiaolongbao", "deepseek_rw", "deepseek_ro", "deepseek"):
            canonical = config.resolve_member_id(member, self.team)
            profiles = self.team["members"][canonical]["cli"]["task_profiles"]
            for profile in (None, "", "  ", "unknown"):
                with self.subTest(member=member, profile=profile):
                    if member == "deepseek":
                        result = dispatch.dispatch_deepseek("review", task_kind="research", task_profile=profile)
                    else:
                        result = dispatch.dispatch_cli(member, "task", task_kind="code", task_profile=profile)
                    self.assertTrue(result.startswith("[ERROR]"), result)
                    self.assertIn("必须显式传入", result)
                    self.assertIn(", ".join(profiles), result)
        self.assert_rejected()

    def test_explicit_overrides_rejected_even_for_allowed_values(self):
        for member, kwargs in (
            ("codex_ro", {"model": "gpt-5-mini"}),
            ("codex_rw", {"effort": "low"}),
            ("deepseek_ro", {"model": "deepseek-reasoner"}),
            ("deepseek_rw", {"effort": "off"}),
        ):
            with self.subTest(member=member):
                result = dispatch.dispatch_cli(member, "task", task_kind="code", task_profile="development", **kwargs)
                self.assertIn("task_profile", result)
        result = dispatch.dispatch_deepseek("task", task_kind="research", task_profile="debug", effort="off")
        self.assertIn("task_profile", result)
        self.assert_rejected()

    def test_profile_wins_over_task_kind_and_history(self):
        cmd, meta = dispatch.build_deepseek_command("ds", task_kind="planning", task_profile="research")
        self.assertEqual(Path(cmd[cmd.index("--patch") + 1]).name, "low.yml")
        self.assertEqual(meta["effective_effort"], "low")
        self.assertEqual(meta["route_reason"], "explicit")
        cmd, meta = dispatch.build_cli_command("codex_ro", "test", "/fake", task_kind="code", task_profile="copy")
        self.assertIn('model_reasoning_effort="low"', cmd)
        self.assertEqual(meta["model"], "gpt-5-mini")
        self.assertEqual(meta["route_reason"], "explicit")

    def test_headless_is_production_default_with_real_readonly_sandbox(self):
        import inspect

        policies = self.team["policies"]
        self.assertIs(policies["require_visible_terminal"], False)
        self.assertEqual(policies["headless_allowed_members"], [])
        self.assertIs(
            inspect.signature(dispatch.dispatch_cli).parameters["terminal"].default,
            False,
        )
        self.assertIs(
            inspect.signature(dispatch.validate_cli_dispatch).parameters["terminal"].default,
            False,
        )
        self.assertIs(
            inspect.signature(dispatch.dispatch_deepseek).parameters["terminal"].default,
            False,
        )
        self.assertIs(
            inspect.signature(dispatch.validate_deepseek_dispatch).parameters["terminal"].default,
            False,
        )
        deepseek_final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "ok"})
        with patch.object(
            dispatch.subprocess,
            "run",
            return_value=Mock(returncode=0, stdout=deepseek_final, stderr=""),
        ) as run:
            dispatch.dispatch_cli(
                "codex_ro", "task", task_kind="research", task_profile="research",
            )
            codex_cmd = run.call_args.args[0]
            self.assertIn("--sandbox", codex_cmd)
            self.assertIn("read-only", codex_cmd)
        with patch.object(
            dispatch.subprocess,
            "run",
            return_value=Mock(returncode=0, stdout=deepseek_final, stderr=""),
        ) as run:
            dispatch.dispatch_cli(
                "deepseek_ro", "task", task_kind="research", task_profile="research",
            )
            deepseek_cmd = run.call_args.args[0]
            self.assertIn("--permission-mode", deepseek_cmd)
            self.assertEqual(deepseek_cmd[deepseek_cmd.index("--permission-mode") + 1], "read-only")

    def test_terminal_true_rejected_with_resume_hint(self):
        opts = dict(terminal=True, task_kind="research", task_profile="research")
        for member in ("codex_ro", "claude_adb", "deepseek_ro", "deepseek_rw", "antigravity"):
            with self.subTest(member=member):
                res = dispatch.dispatch_cli(member, "task", **opts)
                self.assertIn("旧交互式终端自动打字派单模式已移除", res)
                self.assertIn("manage.py resume", res)
        deepseek_res = dispatch.dispatch_deepseek("task", **opts)
        self.assertIn("旧交互式终端自动打字派单模式已移除", deepseek_res)
        self.assertIn("manage.py resume", deepseek_res)
        self.assert_rejected()

    def test_open_new_terminal_activates_and_focuses_window(self):
        from cowork import terminal
        calls = []

        def fake_osa(script, timeout=8.0):
            calls.append(script)
            if "get id of windows" in script:
                return "10, 11" if len([c for c in calls if "get id of windows" in c]) == 1 else "10, 11, 42"
            return ""

        with patch.object(terminal.shutil, "which", return_value="/usr/bin/osascript"), \
             patch.object(terminal.sys, "platform", "darwin"), \
             patch.object(terminal, "_osascript", side_effect=fake_osa), \
             patch.object(terminal.time, "sleep"):
            fields = terminal.open_new_terminal("echo hi", activate=True)
        self.assertEqual(fields, {"macos_window_id": "42"})
        self.assertTrue(any("set frontmost of window id 42 to true" in c for c in calls))

    def test_async_preflight_does_not_create_jobs_or_charge_budget(self):
        for kind, request in (("cli", dict(member="codex_ro", prompt="task")), ("deepseek", dict(task="task"))):
            with self.subTest(kind=kind):
                result = reviews.start_job(kind, task_kind="research", **request)
                self.assertIn("task_profile", result["error"])
        for kind, request in (("cli", dict(member="codex_ro", prompt="task")), ("deepseek", dict(task="task"))):
            with self.subTest(kind=kind, terminal=True):
                result = reviews.start_job(
                    kind, task_kind="research", task_profile="research",
                    terminal=True, **request,
                )
                self.assertIn("manage.py resume", result["error"])
        self.assert_rejected()
