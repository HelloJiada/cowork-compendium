"""Unit tests for manage.py init interactive onboarding, hidden-CLI filtering & smart doctor()."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import cli, config, dashboard, dispatch


class InitAutoDiscoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.team_path = self.root / "team.json"
        base = copy.deepcopy(config.load_team())
        for entry in base["members"].values():
            entry.pop("paused", None)
            entry.pop("paused_reason", None)
            entry.pop("hidden", None)
        base.pop("pm", None)
        self.team_path.write_text(json.dumps(base, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_config_rejects_hidden_without_paused(self) -> None:
        bad = json.loads(self.team_path.read_text(encoding="utf-8"))
        bad["members"]["grok"]["hidden"] = True
        bad_path = self.root / "bad_team.json"
        bad_path.write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "requires paused=true"):
            config.load_team(bad_path)

    def test_scan_lists_installed_and_cross_family_recommended_clis(self) -> None:
        installed_bins = {"claude": "/usr/local/bin/claude", "codex": "/usr/local/bin/codex"}
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            scan = cli.scan_local_clis(team_path=self.team_path)
        self.assertEqual(sorted(i["id"] for i in scan["installed_clis"]), ["claude", "codex"])
        rec_ids = [i["id"] for i in scan["recommended_clis"]]
        self.assertNotIn("claude", rec_ids)
        self.assertNotIn("codex", rec_ids)
        self.assertTrue(len(rec_ids) >= 5)
        self.assertTrue(scan["recommended_clis"][0]["cross_family_complement"])

    def test_interactive_onboarding_asks_team_members_and_pm_and_hides_unselected(self) -> None:
        # Machine has 3 CLIs installed: claude (#1), codex (#2), agy_worker (#3)
        installed_bins = {
            "agy": "/usr/local/bin/agy",
            "claude": "/usr/local/bin/claude",
            "codex": "/usr/local/bin/codex",
        }
        answers = iter(["1,3", "1"])  # Select #1 (claude) & #3 (agy_worker), assign #1 (claude) as PM
        printed: list[str] = []

        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            res = cli.run_init_interactive(
                team_path=self.team_path,
                input_fn=lambda prompt: (printed.append(prompt), next(answers))[1],
                print_fn=printed.append,
            )

        joined = "\n".join(printed)
        self.assertIn("本机已有 CLI 清单", joined)
        self.assertIn("推荐加入的 CLI 清单", joined)
        self.assertIn("请选择要加入团队的 CLI", joined)
        self.assertIn("请指派哪位成员担任默认 PM", joined)
        self.assertEqual(res["pm"], "claude")
        self.assertEqual(sorted(m["id"] for m in res["enabled"]), ["agy_worker", "claude"])
        self.assertIn("codex", [m["id"] for m in res["hidden"]])

        loaded = config.load_team(self.team_path)
        self.assertNotIn("pm", loaded)  # No static fallback PM written to team.json
        self.assertTrue(loaded["members"]["codex"].get("hidden"))
        self.assertTrue(loaded["members"]["codex"].get("paused"))
        self.assertTrue(loaded["members"]["grok"].get("hidden"))

        with patch.dict(os.environ, {
            "COWORK_USAGE_FILE": str(self.root / "ledger.jsonl"),
            "COWORK_MONITOR_DIR": str(self.root / "monitor"),
            "COWORK_QUOTA_FILE": str(self.root / "quota.json"),
            "COWORK_SESSIONS_FILE": str(self.root / "sessions.json"),
            "COWORK_TASK_SESSIONS_FILE": str(self.root / "task_sessions.json"),
            "COWORK_MCP_PID_FILE": str(self.root / "offline.pid"),
            "COWORK_ANTIGRAVITY_BRAIN_DIR": str(self.root / "empty-brain"),
        }), patch.object(config, "load_team", return_value=loaded), \
             patch.object(cli, "load_team", return_value=loaded), \
             patch.object(dashboard.config, "load_team", return_value=loaded), \
             patch.object(dashboard.provider_quota, "get_cached_quotas", return_value={}), \
             patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)), \
             patch.object(cli, "_http_mcp_health", return_value={"ok": True, "running": False, "pid": None, "stale": False}):
            ov = dashboard.build_overview_payload()
            self.assertEqual(sorted(m["id"] for m in ov["members"]), ["agy_worker", "claude"])
            doc = cli.doctor()
            self.assertTrue(doc["ok"], doc)
            self.assertEqual(sorted(doc["required_binaries"].keys()), ["claude"])

    def test_noninteractive_members_pm_and_dry_run(self) -> None:
        installed_bins = {"claude": "/bin/claude", "codex": "/bin/codex", "doubao": "/bin/doubao"}
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            preview = cli.init_workspace(dry_run=True, members=["claude", "doubao"], pm="doubao", team_path=self.team_path)
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["pm"], "doubao")
            self.assertEqual(sorted(m["id"] for m in preview["enabled"]), ["claude", "doubao"])
            self.assertNotIn("hidden", json.loads(self.team_path.read_text())["members"]["codex"])

            applied = cli.init_workspace(dry_run=False, members=["claude", "doubao"], pm="doubao", team_path=self.team_path)
            self.assertTrue(applied["changed"])
            self.assertEqual(applied["pm"], "doubao")
        loaded = config.load_team(self.team_path)
        self.assertNotIn("hidden", loaded["members"]["claude"])
        self.assertNotIn("hidden", loaded["members"]["doubao"])
        self.assertTrue(loaded["members"]["codex"].get("hidden"))
        self.assertTrue(loaded["members"]["grok"].get("hidden"))

    def test_scan_detects_deepseek_when_ds_full_path_returned(self) -> None:
        installed_bins = {"ds": "/usr/local/bin/ds", "codex": "/usr/local/bin/codex"}
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            scan = cli.scan_local_clis(team_path=self.team_path)
            installed_map = {item["id"]: item for item in scan["installed_clis"]}
            self.assertIn("deepseek", installed_map)
            self.assertEqual(installed_map["deepseek"]["path"], "/usr/local/bin/ds")
            self.assertNotIn("deepseek", [item["id"] for item in scan["recommended_clis"]])
            res = cli.init_workspace(dry_run=True, members=["deepseek", "codex"], pm="codex", team_path=self.team_path)
        summary_no_scan = cli._render_init_summary(res, include_scan=False)
        self.assertNotIn("本机已有 CLI 清单", summary_no_scan)
        self.assertIn("当前指派 PM: codex", summary_no_scan)

    def test_zero_installed_clis_does_not_corrupt_pm_and_last_remove_rejected(self) -> None:
        before = self.team_path.read_text(encoding="utf-8")
        with patch.object(dispatch, "resolve_bin", return_value=None):
            res = cli.init_workspace(dry_run=False, team_path=self.team_path)
        self.assertTrue(res["ok"])
        self.assertFalse(res["changed"])
        self.assertIn("保持现有配置不变", res["warning"])
        self.assertEqual(self.team_path.read_text(encoding="utf-8"), before)
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: "/bin/codex" if name == "codex" else None):
            cli.init_workspace(dry_run=False, members=["codex"], pm="codex", team_path=self.team_path)
            with self.assertRaisesRegex(ValueError, "至少需要保留 1 个已启用的 CLI"):
                cli.init_workspace(dry_run=False, remove=["codex"], team_path=self.team_path)

    def test_manual_pause_reason_preserved_and_not_resurrected_by_init_yes(self) -> None:
        data = json.loads(self.team_path.read_text(encoding="utf-8"))
        data["members"]["claude"]["paused"] = True
        data["members"]["claude"]["paused_reason"] = "Manually paused: subscription inactive"
        self.team_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        installed_bins = {"agy": "/bin/agy", "claude": "/bin/claude", "codex": "/bin/codex"}
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            cli.init_workspace(dry_run=False, members=["agy_worker", "codex"], pm="agy_worker", team_path=self.team_path)
            mid = config.load_team(self.team_path)
            self.assertTrue(mid["members"]["claude"].get("paused"))
            self.assertTrue(mid["members"]["claude"].get("hidden"))
            self.assertEqual(mid["members"]["claude"]["paused_reason"], "Manually paused: subscription inactive")

            cli.init_workspace(dry_run=False, team_path=self.team_path)
            after = config.load_team(self.team_path)
            self.assertTrue(after["members"]["claude"].get("paused"))
            self.assertEqual(after["members"]["claude"]["paused_reason"], "Manually paused: subscription inactive")

    def test_flag_conflicts_and_interactive_alias_selection(self) -> None:
        installed_bins = {"ds": "/bin/ds", "codex": "/bin/codex", "doubao": "/bin/doubao"}
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            with self.assertRaisesRegex(ValueError, "--pm 与 --remove"):
                cli.init_workspace(dry_run=True, pm="codex", remove=["codex"], team_path=self.team_path)
            with self.assertRaisesRegex(ValueError, "--members 与 --remove"):
                cli.init_workspace(dry_run=True, members=["codex", "doubao"], remove=["doubao"], team_path=self.team_path)
            with self.assertRaisesRegex(ValueError, "--add 与 --remove"):
                cli.init_workspace(dry_run=True, add=["codex"], remove=["codex"], team_path=self.team_path)
            answers = iter(["DeepSeek, codex", "DeepSeek"])
            res = cli.run_init_interactive(
                dry_run=True,
                team_path=self.team_path,
                input_fn=lambda _p: next(answers),
                print_fn=lambda _m: None,
            )
            self.assertEqual(sorted(m["id"] for m in res["enabled"]), ["codex", "deepseek"])
            self.assertEqual(res["pm"], "deepseek")

    def test_compendium_html_hides_hidden_members_everywhere(self) -> None:
        spec = importlib.util.spec_from_file_location("render_compendium_html", ROOT / "tools" / "render_compendium_html.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        installed_bins = {"agy": "/bin/agy", "codex": "/bin/codex"}
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: installed_bins.get(name)):
            cli.init_workspace(dry_run=False, members=["agy_worker", "codex"], pm="agy_worker", team_path=self.team_path)
        loaded = config.load_team(self.team_path)
        html = mod.render_html(loaded, config.load_guide(), {"bindings": {}}, cooldowns={})
        self.assertIn("card-agy_worker", html)
        self.assertIn("card-codex", html)
        self.assertNotIn("card-grok", html)
        self.assertNotIn('"grok":', html)
        self.assertNotIn("card-doubao", html)
        self.assertNotIn('"doubao":', html)


if __name__ == "__main__":
    unittest.main()
