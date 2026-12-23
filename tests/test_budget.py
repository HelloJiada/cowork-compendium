import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, cli, config, dispatch, reviews
from tests._helpers import patch_unpaused_team


def _team_with_budget(**limits):
    team = config.load_team()
    team["budget"] = {"enforce": True, **limits}
    return team


class BudgetLedgerTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_first_finish_wins_and_acceptance_is_unique(self):
        team = _team_with_budget(daily_calls=10)
        args = dict(member="claude", task_kind="code", team=team, task_id="one")
        aid = budget.begin_dispatch(**args, model="gpt-5", prompt_chars=10)
        budget.finish_dispatch(aid, outcome="stopped")
        budget.finish_dispatch(aid, outcome="ok")
        self.assertEqual(budget.ledger_snapshot()["attempts"][-1]["outcome"], "stopped")
        budget.record_acceptance(**args, attempt_id=aid, outcome="passed")
        ok = budget.begin_dispatch(**args, model="gpt-5", prompt_chars=10)
        budget.finish_dispatch(ok)
        for task in ("other", "one", "one"):
            budget.record_acceptance(**dict(args, task_id=task), attempt_id=ok, outcome="passed")
        self.assertEqual([a["source_attempt_id"] for a in budget.ledger_snapshot()["acceptances"]],
                         [None, None, ok, None])

    def test_async_stop_survives_artifact_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, "STATE_DIR", Path(tmp)):
            with reviews.database() as db:
                db.execute("INSERT INTO reviews(id,status) VALUES('job','running')")
            with patch.object(sys, "stdin", io.StringIO("{}")), patch.object(
                    reviews, "dispatch_cli", return_value="[STOPPED] stage"):
                reviews.run("job")
            self.assertEqual(reviews.read("job")["status"], "stopped")
            with reviews.database() as db:
                db.execute("DELETE FROM reviews WHERE id='job'")
            self.assertEqual(reviews.read("job")["status"], "stopped")

    def test_begin_and_finish_merge_into_one_attempt(self):
        team = _team_with_budget(daily_calls=10)
        attempt_id = budget.begin_dispatch(
            member="claude_adb",
            team=team,
            model="gpt-5",
            requested_effort="high",
            effective_effort="high",
            task_kind="code",
            prompt_chars=400,
            source="test",
        )
        budget.finish_dispatch(
            attempt_id,
            outcome="ok",
            output_chars=200,
            usage={"input_tokens": 120, "cached_input_tokens": 20, "output_tokens": 60},
            duration_ms=12.5,
        )
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["totals"]["input_tokens"], 120)
        self.assertEqual(summary["totals"]["cached_input_tokens"], 20)
        self.assertEqual(summary["totals"]["output_tokens"], 60)
        self.assertEqual(summary["by_member"]["claude"]["calls"], 1)
        self.assertEqual(summary["by_model"]["gpt-5"], 1)
        self.assertEqual(summary["by_task_kind"]["code"], 1)
        self.assertEqual(summary["by_outcome"]["ok"], 1)

    def test_estimated_tokens_when_no_usage(self):
        team = _team_with_budget(daily_calls=10)
        attempt_id = budget.begin_dispatch(member="xiaolongbao", team=team, task_kind="writing", prompt_chars=401)
        budget.finish_dispatch(attempt_id, outcome="ok", output_chars=81)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["input_tokens"], 101)
        self.assertEqual(summary["totals"]["output_tokens"], 21)
        self.assertEqual(summary["totals"]["estimated_calls"], 1)

    def test_summarize_reuses_snapshot_and_filters_by_day(self):
        team = _team_with_budget(daily_calls=10)
        attempt_id = budget.begin_dispatch(
            member="deepseek", team=team, task_kind="code", task_id="snap", prompt_chars=12
        )
        budget.finish_dispatch(
            attempt_id,
            outcome="ok",
            usage={"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 2},
        )
        day = budget.today()
        snapshot = budget.ledger_snapshot()
        expected = budget.summarize(day)
        with patch.object(
            budget, "ledger_snapshot",
            side_effect=AssertionError("snapshot path must not re-read the ledger"),
        ):
            self.assertEqual(budget.summarize(day, snapshot=snapshot), expected)
            other_day = "2000-01-01"
            filtered = budget.summarize(other_day, snapshot=snapshot)
        self.assertEqual(filtered["totals"]["calls"], 0)
        self.assertEqual(filtered["day"], other_day)

    def test_rejected_call_is_not_recorded(self):
        team = _team_with_budget(daily_calls=1)
        budget.begin_dispatch(member="claude", team=team, prompt_chars=4)
        with self.assertRaisesRegex(ValueError, "预算超限"):
            budget.begin_dispatch(member="codex", team=team, prompt_chars=4)
        self.assertEqual(budget.summarize()["totals"]["calls"], 1)

    def test_member_and_token_caps(self):
        team = _team_with_budget(daily_calls=10, member_daily_calls={"claude": 1})
        budget.begin_dispatch(member="claude", team=team, prompt_chars=4)
        with self.assertRaisesRegex(ValueError, "成员 claude 调用次数"):
            budget.begin_dispatch(member="claude_adb", team=team, prompt_chars=4)
        budget.begin_dispatch(member="codex", team=team, prompt_chars=4)

        team = _team_with_budget(daily_calls=10, daily_input_tokens=50)
        with self.assertRaisesRegex(ValueError, "输入 token"):
            budget.begin_dispatch(member="claude", team=team, prompt_chars=204)
        attempt_id = budget.begin_dispatch(member="claude", team=team, prompt_chars=40)
        budget.finish_dispatch(attempt_id, outcome="ok", usage={"output_tokens": 7})

        team = _team_with_budget(daily_calls=10, daily_output_tokens=10)
        attempt_id = budget.begin_dispatch(member="claude", team=team, prompt_chars=4)
        budget.finish_dispatch(attempt_id, outcome="ok", usage={"output_tokens": 10})
        with self.assertRaisesRegex(ValueError, "输出 token"):
            budget.begin_dispatch(member="codex", team=team, prompt_chars=4)

    def test_budget_disabled_still_records_but_does_not_block(self):
        team = config.load_team()
        team.pop("budget", None)
        for _ in range(3):
            budget.begin_dispatch(member="claude", team=team, prompt_chars=4)
        self.assertEqual(budget.summarize()["totals"]["calls"], 3)

    def test_budget_status_remaining(self):
        team = _team_with_budget(daily_calls=5, daily_input_tokens=1000, daily_output_tokens=500)
        attempt_id = budget.begin_dispatch(member="claude", team=team, prompt_chars=40)
        budget.finish_dispatch(attempt_id, outcome="ok", usage={"input_tokens": 10, "output_tokens": 20})
        status = budget.budget_status(team=team)
        self.assertTrue(status["ok"])
        self.assertTrue(status["enforce"])
        self.assertEqual(status["remaining"], {"calls": 4, "input_tokens": 990, "output_tokens": 480})
        self.assertEqual(status["summary"]["totals"]["calls"], 1)

    def test_budget_config_validation(self):
        team = config.load_team()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for bad in (
                "not-an-object",
                {"unknown": 1},
                {"enforce": "yes"},
                {"daily_calls": 0},
                {"daily_input_tokens": "100"},
                {"member_daily_calls": []},
                {"member_daily_calls": {"ghost": 3}},
                {"member_daily_calls": {"claude": 0}},
            ):
                broken = json.loads(json.dumps(team))
                broken["budget"] = bad
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "budget"):
                    config.load_team(path)


class BudgetDispatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="deepseek")  # Codex is a worker in this scenario.

    def test_dispatch_cli_records_attempt_and_blocks_over_budget(self):
        team = _team_with_budget(daily_calls=1, member_daily_calls={"claude": 1})
        team["pm"] = "codex"
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="ok")) as run:
            self.assertEqual(
                dispatch.dispatch_cli("claude", "task", reviewer="deepseek", task_kind="code", task_profile="development", terminal=False),
                "ok",
            )
            blocked = dispatch.dispatch_cli("claude", "task2", reviewer="deepseek", task_kind="code", task_profile="development", terminal=False)
        self.assertIn("[ERROR]", blocked)
        self.assertIn("预算超限", blocked)
        self.assertEqual(run.call_count, 1)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["by_member"]["claude"]["calls"], 1)
        self.assertEqual(summary["by_model"]["gpt-5"], 1)
        self.assertEqual(summary["by_outcome"]["ok"], 1)

    def test_dispatch_deepseek_records_usage_event(self):
        team = _team_with_budget(daily_calls=5)
        final = json.dumps({
            "type": "final", "sessionId": "session-deepseek-budget", "reason": {"kind": "completed"}, "text": "ok",
        })
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout=final)):
            self.assertEqual(
                dispatch.dispatch_deepseek("task", author="codex", task_kind="code", task_profile="development", task_id="deepseek-test", terminal=False),
                "ok",
            )
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["by_member"]["deepseek"]["calls"], 1)
        self.assertEqual(summary["by_model"]["deepseek-reasoner"], 1)
        self.assertEqual(budget.ledger_snapshot()["attempts"][-1]["task_id"], "deepseek-test")
        self.assertEqual(summary["by_outcome"]["ok"], 1)

    def test_async_job_start_checks_budget_and_records(self):
        team = _team_with_budget(daily_calls=1)
        meta = {"model": "gpt-5", "effort": "medium (auto:code)", "effective_effort": "medium"}
        with patch.object(reviews, "validate_cli_dispatch", return_value=(team, {}, [], meta)), \
             patch.object(reviews, "_spawn_job", return_value=("job-1", None)) as spawn, \
             patch.object(reviews, "_attach_artifacts", side_effect=lambda row, key: row):
            result = reviews.start_job("cli", member="claude", prompt="task", reviewer="deepseek", task_kind="code", task_profile="development")
            self.assertEqual(result["job_id"], "job-1")
            blocked = reviews.start_job("cli", member="codex", prompt="task", reviewer="deepseek", task_kind="code", task_profile="development")
        self.assertIn("预算超限", blocked["error"])
        self.assertEqual(spawn.call_count, 1)
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["by_outcome"]["running"], 1)

    def test_budget_cli_status_json_and_text(self):
        team = _team_with_budget(daily_calls=5)
        attempt_id = budget.begin_dispatch(member="xiaolongbao", team=team, prompt_chars=40, task_kind="writing")
        budget.finish_dispatch(attempt_id, outcome="ok", usage={"input_tokens": 10, "output_tokens": 5})
        with patch.object(config, "load_team", return_value=team):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["budget", "--json"]), 0)
            payload = json.loads(output.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["summary"]["totals"]["calls"], 1)
            self.assertEqual(payload["remaining"]["calls"], 4)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["budget"]), 0)
            self.assertIn("xiaolongbao", output.getvalue())


if __name__ == "__main__":
    unittest.main()


class LedgerAttributionTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)

    def test_external_attempt_id_records_one_attempt(self):
        team = _team_with_budget(daily_calls=5)
        team["pm"] = "codex"
        attempt_id = budget.begin_dispatch(
            member="claude", team=team, prompt_chars=40, task_kind="code", source="cli_job",
        )
        with patch.object(dispatch, "load_team", return_value=team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="ok")):
            result = dispatch.dispatch_cli(
                "claude", "task", reviewer="deepseek", task_kind="code", task_profile="development", _budget_attempt_id=attempt_id, terminal=False,
            )
        self.assertEqual(result, "ok")
        summary = budget.summarize()
        self.assertEqual(summary["totals"]["calls"], 1)
        self.assertEqual(summary["by_outcome"], {"ok": 1})

    def test_acceptance_links_ok_attempt_without_reusing(self):
        team = _team_with_budget(daily_calls=10)
        ok_id = budget.begin_dispatch(
            member="claude", team=team, model="gpt-5", effective_effort="medium",
            task_kind="code", prompt_chars=20, task_id="t1",
        )
        budget.finish_dispatch(ok_id, outcome="ok", output_chars=10)
        timeout_id = budget.begin_dispatch(
            member="claude", team=team, model="gpt-5", effective_effort="low",
            task_kind="code", prompt_chars=20, task_id="t2",
        )
        budget.finish_dispatch(timeout_id, outcome="timeout", output_chars=0)
        budget.record_acceptance(member="claude", task_kind="code", outcome="passed", team=team)
        accepted = budget.ledger_snapshot()["acceptances"][-1]
        self.assertEqual(accepted["source_attempt_id"], ok_id)
        self.assertEqual(accepted["effective_effort"], "medium")
        budget.record_acceptance(member="claude", task_kind="code", outcome="passed", team=team)
        accepted_again = budget.ledger_snapshot()["acceptances"][-1]
        self.assertIsNone(accepted_again["source_attempt_id"])

        budget.record_acceptance(
            member="claude", task_kind="code", outcome="passed", team=team, task_id="t2",
        )
        by_task = budget.ledger_snapshot()["acceptances"][-1]
        self.assertIsNone(by_task["source_attempt_id"])

    def test_acceptance_matches_task_id_ok_attempt(self):
        team = _team_with_budget(daily_calls=10)
        first = budget.begin_dispatch(
            member="claude", team=team, model="gpt-5", effective_effort="medium",
            task_kind="code", prompt_chars=20, task_id="task-a",
        )
        budget.finish_dispatch(first, outcome="ok", output_chars=10)
        second = budget.begin_dispatch(
            member="claude", team=team, model="gpt-5", effective_effort="low",
            task_kind="code", prompt_chars=20, task_id="task-b",
        )
        budget.finish_dispatch(second, outcome="ok", output_chars=10)
        budget.record_acceptance(
            member="claude", task_kind="code", outcome="passed", team=team, task_id="task-a",
        )
        accepted = budget.ledger_snapshot()["acceptances"][-1]
        self.assertEqual(accepted["source_attempt_id"], first)
        self.assertEqual(accepted["task_id"], "task-a")

    def test_bound_failure_does_not_repeat_previous_usage(self):
        team = _team_with_budget(daily_calls=10)
        team["pm"] = "codex"
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if "--session-id" in cmd:
                    sid = cmd[cmd.index("--session-id") + 1]
                else:
                    sid = cmd[cmd.index("--resume") + 1]
                if len(calls) == 1:
                    return Mock(returncode=0, stdout=json.dumps({
                        "type": "result", "result": "ok", "session_id": sid,
                        "usage": {"input_tokens": 100, "output_tokens": 50},
                    }), stderr="")
                return Mock(returncode=1, stdout="", stderr="boom")

            with patch.object(dispatch, "load_team", return_value=team), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
                 patch.object(dispatch.subprocess, "run", side_effect=fake_run):
                first = dispatch.dispatch_cli(
                    "claude", "first", cwd=str(project), reviewer="deepseek", task_kind="code", task_profile="development",
                    main_cli="codex", main_session_id="usage-main", terminal=False,
                )
                second = dispatch.dispatch_cli(
                    "claude", "second", cwd=str(project), reviewer="deepseek", task_kind="code", task_profile="development",
                    main_cli="codex", main_session_id="usage-main", terminal=False,
                )
        self.assertEqual(first, "ok")
        self.assertIn("[ERROR]", second)
        attempts = budget.ledger_snapshot()["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["input_tokens"], 100)
        self.assertEqual(attempts[0]["output_tokens"], 50)
        self.assertLess(attempts[1]["input_tokens"], 100)
        self.assertLess(attempts[1]["output_tokens"], 50)
