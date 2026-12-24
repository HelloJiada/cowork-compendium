"""Unit tests for ChatGPT Web model & thinking effort configuration."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for entry in (str(ROOT), str(SRC)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cowork import config  # noqa: E402
from tools.sync_code_first_skill import DEFAULT_SKILL_PATH, check_skill_sync  # noqa: E402


class ChatGPTWebConfigTests(unittest.TestCase):
    def test_team_json_chatgpt_web_defaults(self) -> None:
        team = config.load_team()
        route = config.resolve_web_config("chatgpt_web", task_kind="image", team=team)
        self.assertEqual(route["model"], "gpt-5-pro")
        self.assertEqual(route["ui_model_label"], "GPT-5 Pro")
        self.assertEqual(route["effort"], "medium")
        self.assertEqual(route["ui_effort_label"], "Medium")
        self.assertEqual(route["ui_effort_tick"], 1)
        self.assertFalse(route["fast_mode"])
        self.assertEqual(route["worker_effort_cap"], "high")

    def test_profiles_and_high_effort_cap(self) -> None:
        team = config.load_team()
        complex_route = config.resolve_web_config(
            "chatgpt_web", task_profile="image_complex", team=team,
        )
        self.assertEqual(complex_route["model"], "gpt-5-pro")
        self.assertEqual(complex_route["effort"], "high")
        self.assertEqual(complex_route["ui_effort_tick"], 2)
        self.assertEqual(complex_route["ui_effort_label"], "High")

        draft_route = config.resolve_web_config(
            "chatgpt_web", task_profile="image_draft", team=team,
        )
        self.assertEqual(draft_route["model"], "gpt-5")
        self.assertEqual(draft_route["ui_model_label"], "GPT-5")
        self.assertEqual(draft_route["effort"], "low")
        self.assertEqual(draft_route["ui_effort_tick"], 0)
        self.assertEqual(draft_route["ui_effort_label"], "Light")

        with self.assertRaisesRegex(ValueError, "exceeds automatic cap"):
            config.resolve_web_config("chatgpt_web", effort="xhigh", team=team)

        approved = config.resolve_web_config(
            "chatgpt_web", effort="xhigh", allow_high_effort_override=True, team=team,
        )
        self.assertEqual(approved["effort"], "xhigh")
        self.assertEqual(approved["ui_effort_tick"], 3)
        self.assertEqual(approved["ui_effort_label"], "Extra High")

    def test_web_config_validation_rejects_bad_schema(self) -> None:
        base = config.load_team()
        cases = [
            ("non_https_url", lambda t: t["members"]["chatgpt_web"]["web"].update({"url": "http://chatgpt.com/"})),
            ("unknown_model", lambda t: t["members"]["chatgpt_web"]["web"].update({"default_model": "gpt-999"})),
            ("effort_above_worker_cap", lambda t: t["members"]["chatgpt_web"]["web"].update({"default_effort": "xhigh"})),
            ("non_bool_fast", lambda t: t["members"]["chatgpt_web"]["web"].update({"fast_mode": "off"})),
            ("duplicate_tick", lambda t: t["members"]["chatgpt_web"]["web"]["ui_effort_map"]["high"].update({"tick": 1})),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for label, mutator in cases:
                with self.subTest(label=label):
                    mutated = copy.deepcopy(base)
                    mutator(mutated)
                    path.write_text(json.dumps(mutated), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        config.load_team(path)

    def test_skill_sync_detects_chatgpt_web_effort_drift(self) -> None:
        mutated = copy.deepcopy(config.load_team())
        mutated["members"]["chatgpt_web"]["web"]["default_effort"] = "high"
        skill_text = DEFAULT_SKILL_PATH.read_text(encoding="utf-8")
        ok, diff = check_skill_sync(skill_text, mutated)
        self.assertFalse(ok)
        self.assertIn("high", diff)


if __name__ == "__main__":
    unittest.main()
