import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config


class ConfigLoaderTests(unittest.TestCase):
    def test_load_team_public_defaults(self):
        team = config.load_team()
        self.assertEqual(team["schema_version"], 2)
        self.assertIn(team["pm"], team["members"])
        self.assertTrue(team["policies"]["pm_cannot_author"])
        self.assertTrue(team["policies"]["require_cross_family_review"])
        self.assertEqual(team["pm_by_main_cli"]["deepseek"], "deepseek")
        self.assertEqual(team["pm_by_main_cli"]["ds"], "deepseek")
        self.assertIn("deepseek", team["members"])
        self.assertEqual(team["members"]["deepseek"]["name"], "大米饭")
        self.assertEqual(team["members"]["deepseek"]["family"], "deepseek")
        self.assertEqual(team["members"]["deepseek"]["aliases"], ["ds"])
        # Public config ships every member enabled by default.
        self.assertFalse(any(member.get("paused") is True for member in team["members"].values()))

    def test_resolve_member_id(self):
        team = config.load_team()
        self.assertEqual(config.resolve_member_id("deepseek_ro", team), "deepseek")
        self.assertEqual(config.resolve_member_id("deepseek_rw", team), "deepseek")
        self.assertEqual(config.resolve_member_id("ds", team), "deepseek")
        self.assertEqual(config.resolve_member_id("codex_ro", team), "codex")
        with self.assertRaisesRegex(ValueError, "unknown member"):
            config.resolve_member_id("nonexistent", team)

    def test_resolve_active_pm(self):
        team = config.load_team()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COWORK_ACTIVE_PM", None)
            self.assertEqual(config.resolve_active_pm(team, main_cli="deepseek"), "deepseek")
            self.assertEqual(config.resolve_active_pm(team, main_cli="pi"), "xiaolongbao")
            self.assertEqual(config.resolve_active_pm(team, main_cli="unknown"), team["pm"])
        with patch.dict(os.environ, COWORK_ACTIVE_PM="codex"):
            self.assertEqual(config.resolve_active_pm(team, main_cli="claude"), "codex")
        with patch.dict(os.environ, COWORK_ACTIVE_PM="ghost"):
            with self.assertRaisesRegex(ValueError, "known member"):
                config.resolve_active_pm(team)

    def test_paused_member_validation(self):
        team = config.load_team()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            broken = json.loads(json.dumps(team))
            broken["members"]["claude"]["paused_reason"] = "maintenance"
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "paused_reason requires paused=true"):
                config.load_team(path)
            broken = json.loads(json.dumps(team))
            broken["members"]["claude"]["paused"] = True
            broken["members"]["claude"]["paused_reason"] = "maintenance"
            path.write_text(json.dumps(broken), encoding="utf-8")
            loaded = config.load_team(path)
            self.assertTrue(loaded["members"]["claude"]["paused"])

    def test_load_guide(self):
        guide = config.load_guide()
        self.assertTrue(guide["sections"])
        self.assertTrue(guide["title"])
        self.assertEqual(guide["projects"]["root_personal"], "/path/to/projects")
        self.assertNotIn("/Users/", json.dumps(guide, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
