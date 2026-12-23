import argparse
import io
import json
from contextlib import redirect_stdout
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cowork import budget, cli, config, gate, pm
from tests._helpers import patch_unpaused_team


class PMTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="codex")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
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
        self.assertEqual([p.name for p in (self.root / "tasks/sample").iterdir()], ["brief.md"])
        with self.assertRaises(FileExistsError):
            self.run_pm(cmd)
        self.assertEqual(self.run_pm("board")["tasks"][0]["status"], "planned")
        kw = dict(member="deepseek", task_id="sample", task_kind="research", model="deepseek-reasoner", prompt_chars=20)
        first = budget.begin_dispatch(**kw)
        budget.finish_dispatch(first, usage={"input_tokens": 50, "cached_input_tokens": 20, "output_tokens": 9})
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

        content = self.run_pm("export-thread --task-id sample")["content"]
        for value in ("核算", first, second, "deepseek", "author", "deepseek-reasoner", "ok",
                      "实测 | 50 | 20 | 30 | 9 | 40.00%", "failed", "漏算", "passed", "codex"):
            self.assertIn(value, content)
        self.assertFalse((folder / "thread.md").exists())

    def test_board_finds_legacy_thread_without_brief(self):
        folder = self.root / "tasks/legacy"
        folder.mkdir(parents=True)
        (folder / "thread.md").write_text("历史记录")
        row, = self.run_pm("board")["tasks"]
        self.assertEqual((row["task_id"], row["status"]), ("legacy", "planned"))

    def test_export_cli_and_atomic_output(self):
        folder = self.root / "tasks/sample"
        folder.mkdir(parents=True)
        brief = folder / "brief.md"
        brief.write_text("# 核算")
        out = folder / "thread.md"
        cmd = ["pm", "export-thread", "--task-id", "sample"]
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(cli.main(cmd), 0)
        self.assertTrue(stdout.getvalue().startswith("# 核算"))
        self.assertFalse(out.exists())
        out.write_text("旧文本")
        with patch.object(Path, "replace", side_effect=OSError("failure")), self.assertRaises(OSError):
            self.run_pm(f"export-thread --task-id sample --out {out}")
        self.assertEqual(out.read_text(), "旧文本")
        self.assertEqual(set(folder.iterdir()), {brief, out})
        with redirect_stdout(io.StringIO()) as response:
            self.assertEqual(cli.main(cmd + ["--out", str(out), "--json"]), 0)
        self.assertEqual(json.loads(response.getvalue())["out"], str(out))
        self.assertEqual(out.read_text(), stdout.getvalue())
        out.unlink()
        for target in (brief, folder / "missing"):
            out.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "软链"):
                self.run_pm(f"export-thread --task-id sample --out {out}")
            out.unlink()
        self.assertEqual(brief.read_text(), "# 核算")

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
