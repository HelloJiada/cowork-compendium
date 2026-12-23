import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, cli, config, dispatch, gate, router
from cowork.taxonomy import TASK_SPECS, TaskKind
from tests._helpers import patch_unpaused_team


class ContractAcceptanceTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_task_contracts_declared_for_every_kind(self):
        self.assertEqual(set(TASK_SPECS), set(TaskKind))
        for kind, spec in TASK_SPECS.items():
            with self.subTest(kind=kind):
                contract = spec.contract
                self.assertTrue(contract.deliverables)
                self.assertTrue(all(item.strip() for item in contract.deliverables))
                self.assertTrue(contract.verification.strip())
                self.assertIsInstance(contract.review_required, bool)
                self.assertFalse(contract.cacheable)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["taxonomy", "--json"]), 0)
        data = json.loads(output.getvalue())
        row = next(item for item in data["tasks"] if item["kind"] == "novel_writing")
        self.assertEqual(row["contract"]["deliverables"], ["章节成稿", "字数/连续性/风格"])
        self.assertFalse(row["contract"]["cacheable"])

    def test_check_delivery_records_acceptance_passed_and_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("brief.md", "thread.md", "author.log", "review.md"):
                (root / name).write_text("evidence", encoding="utf-8")
            delivery = dict(
                task_dir=root,
                author="codex",
                reviewer="deepseek",
                author_log=root / "author.log",
                review_file=root / "review.md",
            )
            self.assertTrue(gate.check_delivery(**delivery, task_kind="writing")["ok"])
            (root / "review.md").write_text("[ERROR] bad review\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                gate.check_delivery(**delivery, task_kind="writing")
        summary = budget.summarize()
        self.assertEqual(summary["acceptance"]["passed"], 1)
        self.assertEqual(summary["acceptance"]["failed"], 1)
        self.assertEqual(summary["acceptance"]["by_member"]["codex"], {"passed": 1, "failed": 1})
        self.assertEqual(summary["acceptance"]["by_task_kind"]["writing"], {"passed": 1, "failed": 1})


class RouterTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.team = config.load_team()

    def test_novel_preset_survives_acceptance_history(self):
        args = dict(team=self.team, member="xiaolongbao", task_kind="novel_writing")
        for _ in range(3):
            aid = budget.begin_dispatch(**args, model="gemini-pro", effective_effort="medium", prompt_chars=10)
            budget.finish_dispatch(aid)
            budget.record_acceptance(**args, outcome="passed")
        self.assertEqual(router.recommend_route(**args)["effort"], "medium")

    def test_effort_ladder_uses_capability(self):
        self.assertEqual(router.effort_ladder(self.team, "claude", "code"), ["low", "medium", "high"])
        self.assertEqual(
            router.effort_ladder(self.team, "xiaolongbao", "novel_writing"),
            ["minimal", "low", "medium"],
        )
        self.assertEqual(router.effort_ladder(self.team, "deepseek", "code"), ["off", "low", "high"])
        self.assertEqual(router.effort_ladder(self.team, "xiaolongbao", "script"), [])

    def test_cold_start_keeps_preset(self):
        result = router.recommend_route(self.team, "xiaolongbao", "novel_writing")
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "gemini-pro")
        self.assertEqual(result["effort"], "medium")
        self.assertEqual(result["reason"], "preset")
        self.assertEqual(result["ladder"], ["minimal", "low", "medium"])
        self.assertIsNone(result["next_effort"])

    def test_failed_acceptance_does_not_escalate(self):
        attempt_id = budget.begin_dispatch(
            member="claude", team=self.team, model="gpt-5",
            effective_effort="medium", task_kind="code", prompt_chars=40,
        )
        budget.finish_dispatch(attempt_id, outcome="ok", output_chars=20)
        budget.record_acceptance(member="claude", task_kind="code", outcome="failed", team=self.team)
        result = router.recommend_route(self.team, "claude", "code", allow_adaptive=True)
        self.assertEqual(result["effort"], "medium")
        self.assertEqual(result["reason"], "preset")
        self.assertEqual(result["next_effort"], "high")
        history = result["history"]
        self.assertEqual(history[0]["member"], "claude")
        self.assertEqual(history[0]["acceptance_failed"], 1)

    def test_stable_acceptance_does_not_downshift(self):
        for _ in range(3):
            attempt_id = budget.begin_dispatch(
                member="claude", team=self.team, model="gpt-5",
                effective_effort="medium", task_kind="writing", prompt_chars=40,
            )
            budget.finish_dispatch(attempt_id, outcome="ok", output_chars=20)
            budget.record_acceptance(member="claude", task_kind="writing", outcome="passed", team=self.team)
        result = router.recommend_route(self.team, "claude", "writing", allow_adaptive=True)
        self.assertEqual(result["effort"], "medium")
        self.assertEqual(result["reason"], "preset")

    def test_default_route_is_readonly_preset_report(self):
        attempt_id = budget.begin_dispatch(
            member="claude", team=self.team, model="gpt-5",
            effective_effort="medium", task_kind="code", prompt_chars=40,
        )
        budget.finish_dispatch(attempt_id, outcome="ok", output_chars=20)
        budget.record_acceptance(member="claude", task_kind="code", outcome="failed", team=self.team)
        result = router.recommend_route(self.team, "claude", "code")
        self.assertEqual(result["effort"], "medium")
        self.assertEqual(result["reason"], "preset")
        self.assertEqual(result["history"][0]["acceptance_failed"], 1)

    def test_explicit_effort_is_pinned_and_non_reasoning_has_no_ladder(self):
        result = router.recommend_route(self.team, "claude", "code", explicit_effort="medium")
        self.assertEqual(result["effort"], "medium")
        self.assertEqual(result["reason"], "explicit")
        result = router.recommend_route(self.team, "xiaolongbao", "script")
        self.assertIsNone(result["effort"])
        self.assertEqual(result["reason"], "non_reasoning")
        self.assertEqual(result["ladder"], [])
        with self.assertRaisesRegex(ValueError, "非推理模型"):
            router.recommend_route(self.team, "xiaolongbao", "script", explicit_effort="low")

    def test_route_cli_json(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["route", "--member", "xiaolongbao", "--task-kind", "novel_writing", "--json"]), 0)
        data = json.loads(output.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["effort"], "medium")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["route", "--member", "claude", "--task-kind", "code"]), 0)
        self.assertIn("ladder=low,medium,high", output.getvalue())

    def test_goal_report_counts_work_once_and_includes_reviewer_cost(self):
        def attempt(task, outcome, effort="medium", role="author"):
            args = dict(member="claude", team=self.team, task_id=task, task_kind="code")
            aid = budget.begin_dispatch(**args, effective_effort=effort, role=role)
            budget.finish_dispatch(aid, usage={"input_tokens": 100, "cached_input_tokens": 70,
                                               "output_tokens": 9})
            if outcome:
                budget.record_acceptance(**args, outcome=outcome, attempt_id=aid, require_match=True)

        attempt("one", "passed")
        attempt("two", "failed")
        attempt("two", "passed", effort="high")
        attempt("one", "failed", role="reviewer")
        attempt("pending", None)
        attempt(None, None)
        budget.record_cache_hit(member="claude", team=self.team, task_id="old", task_kind="code")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["route", "--report", "--json"]), 0)
        report = json.loads(output.getvalue())
        for key, expected in dict(total_tasks=3, passed_tasks=2, first_pass_tasks=1, first_pass_rate=0.5,
                                  avg_rework_rounds=0.3333, total_calls=5, total_input_tokens=500,
                                  total_uncached_input_tokens=150, total_cached_input_tokens=350,
                                  total_output_tokens=45, avg_uncached_input_per_passed_task=75,
                                  cache_hit_ratio=0.7).items():
            self.assertEqual(report[key], expected, key)
        row, = report["quality_matrix"]
        self.assertEqual((row["member"], row["task_kind"], row["attempts"]), ("claude", "code", 5))
        self.assertEqual((row["acceptance_passed"], row["acceptance_failed"]), (2, 1))
        self.assertEqual(router.cost_efficiency_report("2000-01-01")["total_tasks"], 0)
        self.assertEqual(report["incomplete_input_calls"], 0)

    def test_report_flags_legacy_incomplete_inputs(self):
        snapshot = {"attempts": [{"task_id": "old", "input_tokens": 100, "cached_input_tokens": 20,
                                  "uncached_input_tokens": 0, "estimated": True}], "acceptances": []}
        with patch.object(budget, "ledger_snapshot", return_value=snapshot) as read:
            report = router.cost_efficiency_report("2026-12-22")
        read.assert_called_once_with("2026-12-22")
        self.assertEqual(report["incomplete_input_calls"], 1)
        self.assertEqual(report["estimated_calls"], 1)
        self.assertEqual(report["passed_tasks"], 0)

    def test_cost_efficiency_report_reuses_snapshot_and_filters_day(self):
        args = dict(team=self.team, member="claude", task_kind="code", task_id="snap-report")
        aid = budget.begin_dispatch(**args, effective_effort="medium", prompt_chars=4)
        budget.finish_dispatch(
            aid,
            usage={"input_tokens": 100, "cached_input_tokens": 70, "output_tokens": 9},
        )
        budget.record_acceptance(**args, outcome="passed", attempt_id=aid, require_match=True)
        day = budget.today()
        snapshot = budget.ledger_snapshot()
        expected = router.cost_efficiency_report(day)
        with patch.object(
            budget, "ledger_snapshot",
            side_effect=AssertionError("snapshot path must not re-read the ledger"),
        ):
            actual = router.cost_efficiency_report(day, snapshot=snapshot)
            other = router.cost_efficiency_report("2000-01-01", snapshot=snapshot)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["total_tasks"], 1)
        self.assertEqual(actual["passed_tasks"], 1)
        self.assertEqual(other["total_tasks"], 0)
        self.assertEqual(other["total_calls"], 0)

    def test_empty_report_text(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["route", "--report"]), 0)
        self.assertIn("total_tasks=0", output.getvalue())


class CacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.team = config.load_team()

    def test_allow_cache_is_noop_without_state_cache(self):
        team = json.loads(json.dumps(self.team))
        team["pm"] = "codex"
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(config, "STATE_DIR", budget.LEDGER_FILE.parent.parent), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="cached answer")) as run:
            first = dispatch.dispatch_cli(
                "claude", "写一段文案", reviewer="deepseek", task_kind="writing", task_profile="document", allow_cache=True, terminal=False,
            )
            second = dispatch.dispatch_cli(
                "claude", "写一段文案", reviewer="deepseek", task_kind="writing", task_profile="document", allow_cache=True, terminal=False,
            )
        self.assertEqual(first, "cached answer")
        self.assertEqual(second, "cached answer")
        self.assertEqual(run.call_count, 2)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 2)
        self.assertEqual(summary["totals"]["cache_hits"], 0)
        self.assertFalse((budget.LEDGER_FILE.parent.parent / "cache").exists())

    def test_non_cacheable_kind_is_not_cached(self):
        team = json.loads(json.dumps(self.team))
        team["pm"] = "codex"
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="code ok")) as run:
            dispatch.dispatch_cli("claude", "task", reviewer="deepseek", task_kind="code", task_profile="development", allow_cache=True, terminal=False)
            dispatch.dispatch_cli("claude", "task", reviewer="deepseek", task_kind="code", task_profile="development", allow_cache=True, terminal=False)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(budget.summarize()["totals"]["cache_hits"], 0)

    def test_legacy_cache_config_is_ignored(self):
        team = config.load_team()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for bad in ("yes", {"unknown": 1}, {"enabled": "yes"}, {"ttl_days": 0}):
                broken = json.loads(json.dumps(team))
                broken["cache"] = bad
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.subTest(bad=bad):
                    self.assertEqual(config.load_team(path)["members"], team["members"])


class DispatchAdaptiveTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.team = config.load_team()
        self.team["pm"] = "codex"

    def _seed(self, effort: str, outcome: str, task_kind: str = "code", member: str = "claude"):
        attempt_id = budget.begin_dispatch(
            member=member, team=self.team, model="gpt-5",
            effective_effort=effort, task_kind=task_kind, prompt_chars=40,
        )
        budget.finish_dispatch(attempt_id, outcome="ok" if outcome == "passed" else "error", output_chars=20)
        budget.record_acceptance(member=member, task_kind=task_kind, outcome=outcome, team=self.team)
        return attempt_id

    def _dispatch(self, **kwargs):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="ok")) as run:
            result = dispatch.dispatch_cli("claude", "task", reviewer="deepseek", task_kind="code", terminal=False, **kwargs)
        return result, run

    def test_history_never_substitutes_for_task_profile(self):
        for outcome in ("passed", "passed", "passed", "failed"):
            self._seed("medium", outcome)
            result, run = self._dispatch()
            self.assertIn("task_profile", result)
            run.assert_not_called()

    def test_profile_pins_dispatch_despite_acceptance_history(self):
        for outcome in ("passed", "passed", "passed", "failed"):
            self._seed("medium", outcome)
            result, run = self._dispatch(task_profile="development")
            self.assertEqual(result, "ok")
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")
            latest = budget.ledger_snapshot()["attempts"][-1]
            self.assertEqual(latest["effective_effort"], "medium")
            self.assertEqual(latest["route_reason"], "explicit")

    def test_explicit_effort_cannot_override_profile(self):
        result, run = self._dispatch(task_profile="development", effort="low")
        self.assertIn("task_profile", result)
        run.assert_not_called()


class BoundCacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.team = config.load_team()
        self.team["pm"] = "codex"
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "project"
        self.project.mkdir()

    def _claude_run(self, cmd, **kwargs):
        sid = cmd[cmd.index("--session-id") + 1] if "--session-id" in cmd else cmd[cmd.index("--resume") + 1]
        return Mock(returncode=0, stdout=json.dumps({
            "type": "result", "result": "BOUND_OK", "session_id": sid,
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }), stderr="")

    def test_bound_allow_cache_runs_every_call(self):
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._claude_run) as run:
            first = dispatch.dispatch_cli(
                "claude", "写一段文案", cwd=str(self.project), reviewer="deepseek", task_kind="writing", task_profile="document",
                allow_cache=True, main_cli="codex", main_session_id="m-cache", fresh_session=True, terminal=False,
            )
            second = dispatch.dispatch_cli(
                "claude", "写一段文案", cwd=str(self.project), reviewer="deepseek", task_kind="writing", task_profile="document",
                allow_cache=True, main_cli="codex", main_session_id="m-cache", fresh_session=True, terminal=False,
            )
            third = dispatch.dispatch_cli(
                "claude", "写一段文案", cwd=str(self.project), reviewer="deepseek", task_kind="writing", task_profile="document",
                allow_cache=True, main_cli="codex", main_session_id="m-cache", terminal=False,
            )
        self.assertEqual((first, second, third), ("BOUND_OK", "BOUND_OK", "BOUND_OK"))
        self.assertEqual(run.call_count, 3)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["cache_hits"], 0)
        self.assertEqual(summary["totals"]["calls"], 3)


class DshCacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.team = config.load_team()

    def test_dispatch_deepseek_allow_cache_runs_twice(self):
        final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "DEEPSEEK_CACHED"})
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=final)) as run:
            first = dispatch.dispatch_deepseek("调研问题", task_kind="research", task_profile="research", allow_cache=True, cwd="/tmp", terminal=False)
            second = dispatch.dispatch_deepseek("调研问题", task_kind="research", task_profile="research", allow_cache=True, cwd="/tmp", terminal=False)
        self.assertEqual((first, second), ("DEEPSEEK_CACHED", "DEEPSEEK_CACHED"))
        self.assertEqual(run.call_count, 2)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["cache_hits"], 0)
        self.assertEqual(summary["totals"]["calls"], 2)
