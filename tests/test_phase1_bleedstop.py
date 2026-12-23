"""Regression tests for the 2026-12-22 cowork v3 phase-1 bleed-stop fixes."""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import subprocess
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

from cowork import budget, cli, config, dispatch, pm, reviews, router, sessions, terminal
from tests._helpers import patch_unpaused_team


class RoleAndBoardTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.team = config.load_team()
        self.parser = argparse.ArgumentParser()
        pm.configure(self.parser)

    def test_begin_dispatch_role_annotation_and_inference(self):
        attempt_id = budget.begin_dispatch(
            member="codex_ro", team=self.team, task_kind="doc_review",
            source="codex_review", role="reviewer", prompt_chars=10,
        )
        row = budget.ledger_snapshot()["attempts"][-1]
        self.assertEqual(row["attempt_id"], attempt_id)
        self.assertEqual(row["role"], "reviewer")
        self.assertEqual(budget.infer_attempt_role(row), "reviewer")

        explicit_author = budget.begin_dispatch(
            member="claude", team=self.team, task_kind="doc_review",
            source="dispatch_deepseek", worker="codex_ro", role="author", prompt_chars=10,
        )
        row = next(r for r in budget.ledger_snapshot()["attempts"] if r["attempt_id"] == explicit_author)
        self.assertEqual(budget.infer_attempt_role(row), "author")

        self.assertEqual(budget.infer_attempt_role({"worker": "deepseek_ro"}), "reviewer")
        self.assertEqual(budget.infer_attempt_role({"task_kind": "second_opinion"}), "reviewer")
        self.assertEqual(budget.infer_attempt_role({"source": "dispatch_deepseek"}), "reviewer")
        self.assertEqual(budget.infer_attempt_role({"source": "codex_review"}), "reviewer")
        self.assertEqual(budget.infer_attempt_role({"worker": "claude", "task_kind": "code"}), "author")
        with self.assertRaisesRegex(ValueError, "role"):
            budget.begin_dispatch(member="claude", team=self.team, role="bogus")

    def test_dispatch_and_review_job_pass_explicit_roles(self):
        self.assertEqual(dispatch._attempt_role("codex_ro", task_kind="code"), "reviewer")
        self.assertEqual(dispatch._attempt_role("deepseek_ro", task_kind="code"), "reviewer")
        self.assertEqual(dispatch._attempt_role("deepseek", source="dispatch_deepseek"), "reviewer")
        self.assertEqual(dispatch._attempt_role("claude", task_kind="doc_review"), "reviewer")
        self.assertEqual(dispatch._attempt_role("deepseek_rw", task_kind="code"), "author")
        self.assertEqual(dispatch._attempt_role("claude", task_kind="code"), "author")

        meta = {"model": "gpt-5", "effective_effort": "medium"}
        with patch.object(reviews, "validate_cli_dispatch", return_value=(self.team, {}, [], meta)), \
             patch.object(reviews, "_spawn_job", return_value=("job-role", None)), \
             patch.object(reviews, "_attach_artifacts", side_effect=lambda row, key: row):
            self.assertEqual(
                reviews.start_job(
                    "cli", member="codex_ro", prompt="task", task_kind="doc_review",
                    task_profile="doc_review",
                )["job_id"],
                "job-role",
            )
            self.assertEqual(
                reviews.start_job(
                    "cli", member="claude", prompt="task", task_kind="code",
                    task_profile="development",
                )["job_id"],
                "job-role",
            )
        attempts = budget.ledger_snapshot()["attempts"]
        self.assertEqual([row["role"] for row in attempts], ["reviewer", "author"])

    def test_author_then_reviewer_board_is_review_passed_and_reject_blocks_reviewer(self):
        author = budget.begin_dispatch(
            member="claude", team=self.team, task_kind="code", source="dispatch_cli_bound",
            task_id="mix", model="gpt-5", prompt_chars=40,
        )
        budget.finish_dispatch(author, outcome="ok", usage={"input_tokens": 100, "output_tokens": 20})
        review = budget.begin_dispatch(
            member="codex_ro", worker="codex_ro", team=self.team, task_kind="doc_review",
            source="codex_review", task_id="mix", model="gpt-5-pro", prompt_chars=40,
        )
        budget.finish_dispatch(review, outcome="ok", usage={"input_tokens": 50, "output_tokens": 10})
        budget.record_acceptance(
            member="codex_ro", task_kind="doc_review", team=self.team,
            outcome="failed", task_id="mix", attempt_id=review, reason="reviewer found a bug",
        )
        budget.record_acceptance(
            member="claude", task_kind="code", team=self.team,
            outcome="passed", task_id="mix", attempt_id=author,
        )
        rows = pm.board(budget.ledger_snapshot(), task_id="mix")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "review_passed")
        self.assertEqual(row["attempt_id"], author)
        self.assertEqual(row["member"], "claude")
        self.assertEqual(row["calls"], 2)
        self.assertEqual(row["input_tokens"], 150)
        self.assertEqual(row["output_tokens"], 30)
        self.assertEqual(row["failed_reviews"], 0)

        args = self.parser.parse_args([
            "reject", "--task-id", "mix", "--attempt-id", review, "--reason", "x",
        ])
        with self.assertRaisesRegex(ValueError, "不能对复核尝试执行 pm reject"):
            pm.run(args)

    def test_reviewer_failed_acceptance_is_excluded_from_quality_matrix(self):
        review = budget.begin_dispatch(
            member="codex_ro", worker="codex_ro", team=self.team, task_kind="doc_review",
            source="codex_review", task_id="audit", prompt_chars=20,
        )
        budget.finish_dispatch(review, outcome="ok", usage={"input_tokens": 10, "output_tokens": 2})
        budget.record_acceptance(
            member="codex_ro", task_kind="doc_review", team=self.team,
            outcome="failed", task_id="audit", attempt_id=review, reason="bug report",
        )
        matrix = router.quality_matrix(self.team, member="codex_ro", task_kind="doc_review")
        self.assertEqual(len(matrix), 1)
        self.assertEqual(matrix[0]["attempts"], 1)
        self.assertEqual(matrix[0]["acceptance_failed"], 0)
        self.assertIsNone(matrix[0]["acceptance_rate"])


class UsageAndCacheTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.team = config.load_team()

    def test_normalize_usage_cross_family_cache_semantics(self):
        deepseek = budget._normalize_usage({
            "inputTokens": 100, "cacheReadTokens": 80, "outputTokens": 10,
        })
        self.assertEqual(deepseek, {
            "input_tokens": 180, "uncached_input_tokens": 100,
            "cached_input_tokens": 80, "output_tokens": 10,
        })
        codex = budget._normalize_usage({
            "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10,
        })
        self.assertEqual(codex, {
            "input_tokens": 100, "uncached_input_tokens": 20,
            "cached_input_tokens": 80, "output_tokens": 10,
        })
        claude = budget._normalize_usage({
            "input_tokens": 50, "cache_read_input_tokens": 30, "output_tokens": 5,
        })
        self.assertEqual(claude["input_tokens"], 80)
        self.assertEqual(claude["uncached_input_tokens"], 50)
        self.assertEqual(claude["cached_input_tokens"], 30)
        inverted = budget._normalize_usage({"input_tokens": 50, "cached_input_tokens": 80})
        self.assertEqual(inverted["input_tokens"], 130)
        self.assertEqual(inverted["uncached_input_tokens"], 50)

        pi = sessions.pi_usage([{"usage": {"input": 120, "cacheRead": 20, "output": 8}}])
        self.assertTrue(pi["_input_excludes_cache"])
        norm_pi = budget._normalize_usage(pi)
        self.assertEqual(norm_pi["input_tokens"], 140)
        self.assertEqual(norm_pi["cached_input_tokens"], 20)
        self.assertEqual(norm_pi["uncached_input_tokens"], 120)
        for normalized in (deepseek, codex, claude, inverted, norm_pi):
            if "cached_input_tokens" in normalized:
                self.assertLessEqual(normalized["cached_input_tokens"], normalized["input_tokens"])

        specs = dispatch._cli_specs()
        key, scope = sessions.binding_scope(
            ("deepseek", "main-usage-flag"), "xiaolongbao", specs["xiaolongbao"], "/tmp",
        )
        sessions.update_success(key, scope, "12345678-1234-1234-1234-123456789abc", usage=pi)
        binding = next(row for row in sessions.list_bindings() if row["main_session_id"] == "main-usage-flag")
        self.assertNotIn("_input_excludes_cache", binding["usage_totals"])
        self.assertEqual(binding["usage_totals"]["input_tokens"], 120)
        self.assertEqual(binding["usage_totals"]["cached_input_tokens"], 20)

    def test_deepseek_headless_records_usage_with_and_without_task_id(self):
        def payload(session_id: str) -> str:
            events = [
                {"type": "session", "sessionId": session_id},
                {"type": "status", "phase": "step_end", "usage": {
                    "inputTokens": 100, "cacheReadTokens": 60, "outputTokens": 20, "totalTokens": 180,
                }},
                {"type": "final", "sessionId": session_id, "reason": {"kind": "completed"}, "text": "ok"},
            ]
            return "\n".join(json.dumps(event) for event in events) + "\n"

        outputs = [
            payload("session-headless-none"),
            payload("session-headless-task"),
        ]
        with patch.object(dispatch, "load_team", return_value=self.team), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
             patch.object(dispatch.subprocess, "run", side_effect=[
                 Mock(returncode=0, stdout=outputs[0], stderr=""),
                 Mock(returncode=0, stdout=outputs[1], stderr=""),
             ]):
            self.assertEqual(
                dispatch.dispatch_deepseek(
                    "任务", task_kind="research", task_profile="research",
                    terminal=False, cwd="/tmp",
                ),
                "ok",
            )
            self.assertEqual(
                dispatch.dispatch_deepseek(
                    "任务", task_kind="research", task_profile="research",
                    terminal=False, cwd="/tmp", task_id="deepseek-usage-task",
                ),
                "ok",
            )
        attempts = budget.ledger_snapshot()["attempts"]
        self.assertEqual(len(attempts), 2)
        for attempt in attempts:
            self.assertEqual(attempt["input_tokens"], 160)
            self.assertEqual(attempt["cached_input_tokens"], 60)
            self.assertEqual(attempt["uncached_input_tokens"], 100)
            self.assertEqual(attempt["output_tokens"], 20)
            self.assertEqual(attempt["role"], "reviewer")


class DeadCodeAndStallTests(unittest.TestCase):
    def test_dead_interactive_terminal_functions_removed(self):
        self.assertFalse(hasattr(dispatch, "_dispatch_interactive_pi_terminal"))
        self.assertFalse(hasattr(dispatch, "_dispatch_interactive_terminal"))


class CleanupTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="codex")
        self.team = config.load_team()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for module, name, value in (
            (budget, "LEDGER_FILE", self.root / "usage" / "ledger.jsonl"),
            (sessions, "BINDINGS_FILE", self.root / "sessions" / "bindings.json"),
            (sessions, "TASK_SESSIONS_FILE", self.root / "sessions" / "task_sessions.json"),
            (terminal, "TERMINAL_DIR", self.root / "terminal"),
        ):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _dead_pid() -> int:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=10)
        return proc.pid

    def _rewrite_ledger(self, update) -> None:
        path = Path(budget.ledger_path())
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        update(events)
        path.write_text(
            "\n".join(json.dumps(event, ensure_ascii=False, separators=(",", ":")) for event in events) + "\n",
            encoding="utf-8",
        )

    def _seed_old_running_attempt(self) -> tuple[str, str]:
        stale = budget.begin_dispatch(
            member="claude", team=self.team, task_kind="code", task_id="stale",
            prompt_chars=20,
        )
        fresh = budget.begin_dispatch(
            member="claude", team=self.team, task_kind="code", task_id="fresh",
            prompt_chars=20,
        )
        dead_pid = self._dead_pid()

        def backdate(events):
            for event in events:
                if event.get("attempt_id") == stale:
                    event["ts"] = "2020-01-01T00:00:00+0800"
                    if event.get("phase") == "start":
                        event["pid"] = dead_pid

        self._rewrite_ledger(backdate)
        return stale, fresh

    def test_reconcile_stale_attempts_append_only_and_idempotent(self):
        stale, fresh = self._seed_old_running_attempt()
        ledger = Path(budget.ledger_path())
        before_lines = ledger.read_text(encoding="utf-8").splitlines()

        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200, dry_run=True), 1)
        rows = {row["attempt_id"]: row for row in budget.ledger_snapshot()["attempts"]}
        self.assertEqual(rows[stale]["outcome"], "running")
        self.assertEqual(budget.ledger_snapshot()["attempts"][0]["outcome"], "running")

        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200), 1)
        rows = {row["attempt_id"]: row for row in budget.ledger_snapshot()["attempts"]}
        self.assertEqual(rows[stale]["outcome"], "aborted")
        self.assertEqual(rows[stale]["error"], "stale_running_reconciled")
        self.assertEqual(rows[fresh]["outcome"], "running")
        after_lines = ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(after_lines[:len(before_lines)], before_lines)
        self.assertEqual(len(after_lines), len(before_lines) + 1)
        appended = json.loads(after_lines[-1])
        self.assertEqual(appended["phase"], "finish")
        self.assertEqual(appended["outcome"], "aborted")
        self.assertEqual(appended["error"], "stale_running_reconciled")
        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200), 0)

    def test_reconcile_stale_attempts_skips_live_pid(self):
        attempt = budget.begin_dispatch(
            member="claude", worker="claude", team=self.team, task_kind="code",
            task_id="live-pid", prompt_chars=20,
        )

        def backdate(events):
            for event in events:
                if event.get("attempt_id") == attempt:
                    event["ts"] = "2020-01-01T00:00:00+0800"

        self._rewrite_ledger(backdate)
        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200, dry_run=True), 0)
        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200), 0)
        row = next(r for r in budget.ledger_snapshot()["attempts"] if r["attempt_id"] == attempt)
        self.assertEqual(row["outcome"], "running")
        self.assertEqual(row["pid"], os.getpid())

    def test_reconcile_stale_attempts_skips_no_pid_row_with_active_task_lock(self):
        attempt = budget.begin_dispatch(
            member="claude", worker="claude", team=self.team, task_kind="code",
            task_id="locked-task", prompt_chars=20,
        )

        def drop_pid_and_backdate(events):
            for event in events:
                if event.get("attempt_id") == attempt:
                    event["ts"] = "2020-01-01T00:00:00+0800"
                    event.pop("pid", None)

        self._rewrite_ledger(drop_pid_and_backdate)
        with sessions.task_dispatch_lock("locked-task", "claude"):
            self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=0, dry_run=True), 0)
            self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=0), 0)
        row = next(r for r in budget.ledger_snapshot()["attempts"] if r["attempt_id"] == attempt)
        self.assertEqual(row["outcome"], "running")

    def test_reconcile_stale_attempts_aborts_dead_pid_without_active_lock(self):
        attempt = budget.begin_dispatch(
            member="claude", worker="claude", team=self.team, task_kind="code",
            task_id="dead-task", session_id="dead-session-id", prompt_chars=20,
        )
        dead_pid = self._dead_pid()

        def mark_dead(events):
            for event in events:
                if event.get("attempt_id") == attempt:
                    event["ts"] = "2020-01-01T00:00:00+0800"
                    event["pid"] = dead_pid

        self._rewrite_ledger(mark_dead)
        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200, dry_run=True), 1)
        self.assertEqual(budget.reconcile_stale_attempts(max_age_sec=7200), 1)
        row = next(r for r in budget.ledger_snapshot()["attempts"] if r["attempt_id"] == attempt)
        self.assertEqual(row["outcome"], "aborted")
        self.assertEqual(row["error"], "stale_running_reconciled")

    def test_has_active_dispatch_lock_is_read_only_and_detects_held_locks(self):
        locks_dir = sessions._task_sessions_path().parent / "locks"
        self.assertFalse(locks_dir.exists())
        self.assertFalse(sessions.has_active_dispatch_lock(
            task_id="probe-task", worker="claude", session_id="probe-session",
        ))
        self.assertFalse(locks_dir.exists())
        with sessions.task_dispatch_lock("probe-task", "claude"):
            self.assertTrue(sessions.has_active_dispatch_lock(
                task_id="probe-task", worker="claude",
            ))
            self.assertFalse(sessions.has_active_dispatch_lock(
                task_id="probe-task", worker="other",
            ))
        self.assertFalse(sessions.has_active_dispatch_lock(
            task_id="probe-task", worker="claude",
        ))
        sid = "11111111-1111-1111-1111-111111111111"
        with sessions.dispatch_session_lock("pi", sid):
            self.assertTrue(sessions.has_active_dispatch_lock(session_id=sid))
        self.assertFalse(sessions.has_active_dispatch_lock(session_id=sid))

    def test_cleanup_stale_lock_files_only_removes_old_unlocked(self):
        locks_dir = sessions._bindings_path().parent / "locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        old_lock = locks_dir / "old.lock"
        fresh_lock = locks_dir / "fresh.lock"
        active_lock = locks_dir / "active.lock"
        for path in (old_lock, fresh_lock, active_lock):
            path.write_text("", encoding="utf-8")
        old_time = time.time() - 120
        os.utime(old_lock, (old_time, old_time))
        os.utime(active_lock, (old_time, old_time))
        fd = os.open(active_lock, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            self.assertEqual(sessions.cleanup_stale_lock_files(dry_run=True), 1)
            self.assertTrue(old_lock.exists())
            self.assertEqual(sessions.cleanup_stale_lock_files(), 1)
            self.assertFalse(old_lock.exists())
            self.assertTrue(fresh_lock.exists())
            self.assertTrue(active_lock.exists())
            self.assertEqual(sessions.cleanup_stale_lock_files(), 0)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_cleanup_cli_json_dry_run_and_apply(self):
        stale, _fresh = self._seed_old_running_attempt()
        locks_dir = sessions._bindings_path().parent / "locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        old_lock = locks_dir / "old-cli.lock"
        old_lock.write_text("", encoding="utf-8")
        old_time = time.time() - 120
        os.utime(old_lock, (old_time, old_time))
        with redirect_stdout(io.StringIO()) as out:
            rc = cli.main(["cleanup", "--json", "--dry-run"])
        self.assertEqual(rc, 0)
        preview = json.loads(out.getvalue())
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["stale_attempts"], 1)
        self.assertEqual(preview["terminals_released"], 0)
        self.assertEqual(preview["lock_files_removed"], 1)
        rows = {row["attempt_id"]: row for row in budget.ledger_snapshot()["attempts"]}
        self.assertEqual(rows[stale]["outcome"], "running")
        self.assertTrue(old_lock.exists())

        with redirect_stdout(io.StringIO()) as out:
            rc = cli.main(["cleanup", "--json"])
        self.assertEqual(rc, 0)
        applied = json.loads(out.getvalue())
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["stale_attempts"], 1)
        self.assertEqual(applied["terminals_released"], 0)
        self.assertEqual(applied["lock_files_removed"], 1)
        rows = {row["attempt_id"]: row for row in budget.ledger_snapshot()["attempts"]}
        self.assertEqual(rows[stale]["outcome"], "aborted")
        self.assertFalse(old_lock.exists())

    def test_ledger_snapshot_cache_and_task_filter(self):
        a1 = budget.begin_dispatch(member="claude", team=self.team, task_kind="code", task_id="task-alpha", prompt_chars=10)
        budget.finish_dispatch(a1, outcome="ok", usage={"input_tokens": 100, "output_tokens": 20})
        a2 = budget.begin_dispatch(member="claude", team=self.team, task_kind="code", task_id="task-beta", prompt_chars=10)
        budget.finish_dispatch(a2, outcome="ok", usage={"input_tokens": 50, "output_tokens": 10})
        full1 = budget.ledger_snapshot()
        self.assertEqual(len(full1["attempts"]), 2)
        # Mutating returned snapshot must not corrupt the in-process cache.
        full1["attempts"][0]["task_id"] = "mutated"
        alpha = budget.ledger_snapshot(task_id="task-alpha")
        self.assertEqual([a["attempt_id"] for a in alpha["attempts"]], [a1])
        # Appending a new event invalidates cache immediately.
        a3 = budget.begin_dispatch(member="claude", team=self.team, task_kind="code", task_id="task-alpha", prompt_chars=10)
        alpha2 = budget.ledger_snapshot(task_id="task-alpha")
        self.assertEqual(len(alpha2["attempts"]), 2)
        self.assertEqual(alpha2["attempts"][-1]["attempt_id"], a3)


if __name__ == "__main__":
    unittest.main()
