"""Unit tests for Google Flow model, resolution, aspect ratio and effort configuration."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for entry in (str(ROOT), str(SRC)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cowork import config  # noqa: E402
from tools.sync_code_first_skill import DEFAULT_SKILL_PATH, check_skill_sync  # noqa: E402


class GoogleFlowConfigTests(unittest.TestCase):
    def test_google_flow_image_and_video_defaults(self) -> None:
        team = config.load_team()
        img_route = config.resolve_web_config("google_flow", task_kind="image", task_profile="image_default", team=team)
        self.assertEqual(img_route["model"], "imagen-4")
        self.assertEqual(img_route["ui_model_label"], "Imagen 4")
        self.assertEqual(img_route["effort"], "high")
        self.assertEqual(img_route["ui_effort_label"], "高")
        self.assertEqual(img_route["resolution"], "2K")
        self.assertEqual(img_route["aspect_ratio"], "1:1")
        self.assertEqual(img_route["output_count"], 1)

        draft_route = config.resolve_web_config("google_flow", task_kind="image", task_profile="image_draft", team=team)
        self.assertEqual(draft_route["model"], "imagen-3")
        self.assertEqual(draft_route["ui_model_label"], "Imagen 3")
        self.assertEqual(draft_route["effort"], "medium")
        self.assertEqual(draft_route["resolution"], "1K")
        self.assertEqual(draft_route["output_count"], 1)

        vid_route = config.resolve_web_config("google_flow", task_kind="video", task_profile="video_default", team=team)
        self.assertEqual(vid_route["model"], "veo-3-flash")
        self.assertEqual(vid_route["ui_model_label"], "Veo 3 Flash")
        self.assertEqual(vid_route["effort"], "medium")
        self.assertEqual(vid_route["aspect_ratio"], "16:9")
        self.assertEqual(vid_route["output_count"], 1)

    def test_explicit_overrides_and_invalid_parameters_rejected(self) -> None:
        team = config.load_team()
        overridden = config.resolve_web_config(
            "google_flow",
            task_kind="image",
            aspect_ratio="9:16",
            resolution="1K",
            output_count=2,
            team=team,
        )
        self.assertEqual(overridden["aspect_ratio"], "9:16")
        self.assertEqual(overridden["resolution"], "1K")
        self.assertEqual(overridden["output_count"], 2)

        with self.assertRaisesRegex(ValueError, "resolution"):
            config.resolve_web_config("google_flow", resolution="8K", team=team)
        with self.assertRaisesRegex(ValueError, "aspect_ratio"):
            config.resolve_web_config("google_flow", aspect_ratio="21:9", team=team)
        with self.assertRaisesRegex(ValueError, "output_count"):
            config.resolve_web_config("google_flow", output_count=9, team=team)

    def test_skill_sync_covers_google_flow_web_config(self) -> None:
        team = config.load_team()
        skill_text = DEFAULT_SKILL_PATH.read_text(encoding="utf-8")
        ok, diff = check_skill_sync(skill_text, team)
        self.assertTrue(ok, diff)

        mutated = copy.deepcopy(team)
        mutated["members"]["google_flow"]["web"]["default_effort"] = "low"
        ok_drift, diff_drift = check_skill_sync(skill_text, mutated)
        self.assertFalse(ok_drift)
        self.assertIn("google_flow", diff_drift)


if __name__ == "__main__":
    unittest.main()
