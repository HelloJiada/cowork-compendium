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

from cowork import budget, cache, cli, config, dispatch, gate, router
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
                self.assertIsInstance(contract.cacheable, bool)
        cacheable = {kind.value for kind, spec in TASK_SPECS.items() if spec.contract.cacheable}
        self.assertEqual(
            cacheable,
            {"research", "planning", "writing", "novel_writing", "doc_review", "second_opinion"},
        )
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["taxonomy", "--json"]), 0)
        data = json.loads(output.getvalue())
        row = next(item for item in data["tasks"] if item["kind"] == "novel_writing")
        self.assertEqual(row["contract"]["deliverables"], ["章节成稿", "字数/连续性/风格"])
        self.assertTrue(row["contract"]["cacheable"])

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

    def test_failed_acceptance_without_pass_escalates_one_step(self):
        attempt_id = budget.begin_dispatch(
            member="claude", team=self.team, model="gpt-5",
            effective_effort="medium", task_kind="code", prompt_chars=40,
        )
        budget.finish_dispatch(attempt_id, outcome="ok", output_chars=20)
        budget.record_acceptance(member="claude", task_kind="code", outcome="failed", team=self.team)
        result = router.recommend_route(self.team, "claude", "code")
        self.assertEqual(result["effort"], "high")
        self.assertEqual(result["reason"], "escalated: acceptance_failed_without_pass")
        self.assertEqual(result["next_effort"], None)
        history = result["history"]
        self.assertEqual(history[0]["member"], "claude")
        self.assertEqual(history[0]["acceptance_failed"], 1)

    def test_stable_acceptance_downshifts_one_step(self):
        for _ in range(3):
            attempt_id = budget.begin_dispatch(
                member="claude", team=self.team, model="gpt-5",
                effective_effort="medium", task_kind="writing", prompt_chars=40,
            )
            budget.finish_dispatch(attempt_id, outcome="ok", output_chars=20)
            budget.record_acceptance(member="claude", task_kind="writing", outcome="passed", team=self.team)
        result = router.recommend_route(self.team, "claude", "writing")
        self.assertEqual(result["effort"], "low")
        self.assertEqual(result["reason"], "downshifted: stable_acceptance")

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


class CacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.team = config.load_team()

    def test_cache_key_and_ttl(self):
        key = cache.make_key(
            member="claude", model="gpt-5", effort="medium",
            task_kind="research", task_profile=None, prompt="p", cwd="/tmp",
            workspace_fingerprint={"git_head": "abc"},
        )
        self.assertEqual(len(key), 64)
        with self.assertRaises(ValueError):
            cache.lookup("../bad", self.team)
        cache.store(
            key, text="answer", member="claude", model="gpt-5", effort="medium",
            task_kind="research", task_profile=None, team=self.team, now=1000.0,
        )
        hit = cache.lookup(key, self.team, now=1000.0 + 86400)
        self.assertEqual(hit["text"], "answer")
        self.assertIsNone(cache.lookup(key, self.team, now=1000.0 + 8 * 86400))

    def test_cache_dispatch_hit_skips_process_and_ledger_counts_cache_hit(self):
        team = json.loads(json.dumps(self.team))
        team["pm"] = "codex"
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch("cowork.cli.workspace_fingerprint", return_value={"git_head": "head", "dirty_sha256": "0" * 64, "dirty_files": 0}), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="cached answer")) as run:
            first = dispatch.dispatch_cli(
                "claude", "写一段文案", reviewer="deepseek", task_kind="writing", allow_cache=True, terminal=False,
            )
            second = dispatch.dispatch_cli(
                "claude", "写一段文案", reviewer="deepseek", task_kind="writing", allow_cache=True, terminal=False,
            )
        self.assertEqual(first, "cached answer")
        self.assertEqual(second, "cached answer")
        self.assertEqual(run.call_count, 1)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["totals"]["cache_hits"], 1)
        self.assertEqual(summary["by_outcome"]["cache_hit"], 1)

    def test_non_cacheable_kind_is_not_cached(self):
        team = json.loads(json.dumps(self.team))
        team["pm"] = "codex"
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="code ok")) as run:
            dispatch.dispatch_cli("claude", "task", reviewer="deepseek", task_kind="code", allow_cache=True, terminal=False)
            dispatch.dispatch_cli("claude", "task", reviewer="deepseek", task_kind="code", allow_cache=True, terminal=False)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(budget.summarize()["totals"]["cache_hits"], 0)

    def test_cache_config_validation(self):
        team = config.load_team()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for bad in ("yes", {"unknown": 1}, {"enabled": "yes"}, {"ttl_days": 0}):
                broken = json.loads(json.dumps(team))
                broken["cache"] = bad
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "cache"):
                    config.load_team(path)


if __name__ == "__main__":
    unittest.main()


class DispatchAdaptiveTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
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

    def test_failed_acceptance_escalates_dispatch_effort(self):
        self._seed("medium", "failed")
        result, run = self._dispatch()
        self.assertEqual(result, "ok")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        latest = budget.ledger_snapshot()["attempts"][-1]
        self.assertEqual(latest["effective_effort"], "high")
        self.assertEqual(latest["route_reason"], "adaptive:escalated: acceptance_failed_without_pass")

    def test_stable_acceptance_downshifts_dispatch_effort(self):
        for _ in range(3):
            self._seed("medium", "passed")
        result, run = self._dispatch()
        self.assertEqual(result, "ok")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
        latest = budget.ledger_snapshot()["attempts"][-1]
        self.assertEqual(latest["route_reason"], "adaptive:downshifted: stable_acceptance")

    def test_explicit_route_params_override_adaptive(self):
        self._seed("medium", "failed")
        result, run = self._dispatch(effort="low")
        self.assertEqual(result, "ok")
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("--effort") + 1], "low")
        self.assertEqual(budget.ledger_snapshot()["attempts"][-1]["route_reason"], "explicit")

        result, run = self._dispatch(task_profile="development")
        self.assertEqual(result, "ok")
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("--effort") + 1], "medium")
        self.assertEqual(budget.ledger_snapshot()["attempts"][-1]["route_reason"], "explicit")

        result, run = self._dispatch(difficulty="high")
        self.assertEqual(result, "ok")
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("--effort") + 1], "high")
        self.assertEqual(budget.ledger_snapshot()["attempts"][-1]["route_reason"], "explicit")


class BoundCacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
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

    def test_bound_cache_hit_and_session_state_isolation(self):
        fingerprint = {"git_head": "h", "dirty_sha256": "0" * 64, "dirty_files": 0}
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch("cowork.cli.workspace_fingerprint", return_value=fingerprint), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._claude_run) as run:
            first = dispatch.dispatch_cli(
                "claude", "写一段文案", cwd=str(self.project), reviewer="deepseek", task_kind="writing",
                allow_cache=True, main_cli="codex", main_session_id="m-cache", fresh_session=True, terminal=False,
            )
            second = dispatch.dispatch_cli(
                "claude", "写一段文案", cwd=str(self.project), reviewer="deepseek", task_kind="writing",
                allow_cache=True, main_cli="codex", main_session_id="m-cache", fresh_session=True, terminal=False,
            )
            third = dispatch.dispatch_cli(
                "claude", "写一段文案", cwd=str(self.project), reviewer="deepseek", task_kind="writing",
                allow_cache=True, main_cli="codex", main_session_id="m-cache", terminal=False,
            )
        self.assertEqual((first, second, third), ("BOUND_OK", "BOUND_OK", "BOUND_OK"))
        self.assertEqual(run.call_count, 2)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["cache_hits"], 1)
        self.assertEqual(summary["totals"]["calls"], 2)


class DeepSeekCacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.team = config.load_team()

    def test_dispatch_deepseek_cache_hit_skips_process(self):
        final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "DeepSeek_CACHED"})
        fingerprint = {"git_head": "h", "dirty_sha256": "0" * 64, "dirty_files": 0}
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch("cowork.cli.workspace_fingerprint", return_value=fingerprint), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=final)) as run:
            first = dispatch.dispatch_deepseek("调研问题", task_kind="research", allow_cache=True, cwd="/tmp", terminal=False)
            second = dispatch.dispatch_deepseek("调研问题", task_kind="research", allow_cache=True, cwd="/tmp", terminal=False)
        self.assertEqual((first, second), ("DeepSeek_CACHED", "DeepSeek_CACHED"))
        self.assertEqual(run.call_count, 1)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["cache_hits"], 1)
        self.assertEqual(summary["totals"]["calls"], 1)
