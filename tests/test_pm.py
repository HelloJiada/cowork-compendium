import argparse
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cowork import budget, config, gate, pm
from tests._helpers import patch_unpaused_team


class PMTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="codex")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(pm, "ROOT", self.root))
        self.assertEqual(config.load_team()["pm"], "codex")
        self.parser = argparse.ArgumentParser()
        pm.configure(self.parser)

    def run_pm(self, line):
        return pm.run(self.parser.parse_args(line.split()))

    def test_card_to_rework_and_review(self):
        cmd = ("start --task-id sample --task-kind research --author deepseek --reviewer codex "
               "--goal 核算 --scope 只读 --deliverable 表格 --verify 复算 --stop 缺数据")
        self.run_pm(cmd)
        with self.assertRaises(FileExistsError):
            self.run_pm(cmd)
        self.assertEqual(self.run_pm("board")["tasks"][0]["status"], "planned")
        kw = dict(member="deepseek", task_id="sample", task_kind="research", model="deepseek-reasoner", prompt_chars=20)
        first = budget.begin_dispatch(**kw)
        budget.finish_dispatch(first, usage={"input_tokens": 50})
        reject = f"reject --task-id sample --attempt-id {first} --reason 漏算"
        self.assertEqual(self.run_pm(reject)["tasks"][0]["status"], "rework")
        with self.assertRaises(ValueError):
            self.run_pm(reject)
        second = budget.begin_dispatch(**kw)
        budget.finish_dispatch(second, usage={"input_tokens": 70})
        folder = self.root / "tasks" / "sample"
        for name in ("author.log", "review.md"):
            (folder / name).write_text("已核对")
        with self.assertRaises(ValueError):
            gate.check_delivery(folder, "deepseek", "codex", folder/"author.log", folder/"review.md",
                                "research", task_id="sample", attempt_id="wrong")
        self.assertEqual(self.run_pm("board")["tasks"][0]["status"], "needs_review")
        gate.check_delivery(folder, "deepseek", "codex", folder/"author.log", folder/"review.md",
                            "research", task_id="sample", attempt_id=second)
        row = self.run_pm("board")["tasks"][0]
        self.assertEqual((row["status"], row["input_tokens"], row["failed_reviews"]), ("review_passed", 120, 1))

    def test_cache_and_older_open_rows_do_not_replace_latest_work(self):
        kw = dict(member="deepseek", model="deepseek-reasoner", task_kind="research")
        old = budget.begin_dispatch(**kw, task_id="a", prompt_chars=20)
        for task in ("a", "b"):
            aid = budget.begin_dispatch(**kw, task_id=task, prompt_chars=20)
            budget.finish_dispatch(aid)
        budget.record_acceptance(**kw, outcome="passed")
        self.assertIsNone(budget.ledger_snapshot()["acceptances"][-1]["source_attempt_id"])
        budget.record_acceptance(**kw, task_id="a", outcome="passed")
        budget.record_cache_hit(**kw, task_id="a")
        row = self.run_pm("board --task-id a")["tasks"][0]
        self.assertEqual((row["status"], row["cache_hits"], row["open_attempts"]),
                         ("review_passed", 1, [old]))

    def test_stopped_is_not_passed(self):
        for _ in range(2):
            aid = budget.begin_dispatch(member="deepseek", model="deepseek-reasoner", task_id="a",
                                        task_kind="research", prompt_chars=20)
            budget.finish_dispatch(aid, outcome="stopped")
        self.assertEqual(self.run_pm("board")["tasks"][0]["status"], "pm_intervention")
        with self.assertRaises(ValueError):
            self.run_pm("board --task-id ../x")
