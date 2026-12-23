"""Anti-drift tests for .agents/skills/code-first-ops/SKILL.md vs config/team.json."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.sync_code_first_skill import (  # noqa: E402
    DEFAULT_SKILL_PATH,
    DEFAULT_TEAM_PATH,
    END_MARKER,
    START_MARKER,
    check_skill_sync,
    load_team_config,
    render_team_routing_block,
)


def _strip_managed_block(skill_text: str) -> str:
    start_idx = skill_text.index(START_MARKER)
    end_idx = skill_text.index(END_MARKER) + len(END_MARKER)
    return skill_text[:start_idx] + skill_text[end_idx:]


class TestCodeFirstSkillSync(unittest.TestCase):
    def setUp(self) -> None:
        self.team = load_team_config(DEFAULT_TEAM_PATH)
        self.skill_text = DEFAULT_SKILL_PATH.read_text(encoding="utf-8")

    def test_skill_is_in_sync_with_team_json(self) -> None:
        ok, detail = check_skill_sync(self.skill_text, self.team)
        self.assertTrue(ok, msg=f"SKILL.md drifted from config/team.json:\n{detail}")

    def test_detects_channel_routing_code_drift(self) -> None:
        mutated = copy.deepcopy(self.team)
        mutated["channel_routing"]["code"] = ["codex_rw"]
        ok, detail = check_skill_sync(self.skill_text, mutated)
        self.assertFalse(ok)
        self.assertIn("codex_rw", detail)

    def test_detects_pausing_active_member_drift(self) -> None:
        mutated = copy.deepcopy(self.team)
        active_id = next(
            (
                mid
                for mid, info in mutated["members"].items()
                if isinstance(info, dict) and info.get("paused") is not True
            ),
            None,
        )
        self.assertIsNotNone(active_id, msg="Expected at least one active member in team.json")
        mutated["members"][active_id]["paused"] = True
        mutated["members"][active_id]["paused_reason"] = "临时停用测试"
        ok, detail = check_skill_sync(self.skill_text, mutated)
        self.assertFalse(ok)
        self.assertIn("临时停用测试", detail)

    def test_detects_unpausing_member_drift_without_member_coupling(self) -> None:
        # Independent fixture guarantees unpause detection regardless of live team.json pause state.
        base_team = {
            "pm": "alpha",
            "members": {
                "alpha": {"name": "Alpha", "family": "gpt"},
                "beta": {
                    "name": "Beta",
                    "family": "deepseek",
                    "paused": True,
                    "paused_reason": "维护暂停",
                },
            },
            "review_candidates": ["alpha", "beta"],
            "channel_routing": {"code": ["alpha_rw"]},
        }
        synthetic_skill = f"# Header\n\n{render_team_routing_block(base_team)}\n\n# Footer\n"
        ok_initial, _ = check_skill_sync(synthetic_skill, base_team)
        self.assertTrue(ok_initial)

        unpaused_fixture = copy.deepcopy(base_team)
        unpaused_fixture["members"]["beta"]["paused"] = False
        ok_after, detail_after = check_skill_sync(synthetic_skill, unpaused_fixture)
        self.assertFalse(ok_after)
        self.assertIn("维护暂停", detail_after)

        # Also dynamically flip any currently paused member in live config/team.json when present.
        mutated_live = copy.deepcopy(self.team)
        paused_id = next(
            (
                mid
                for mid, info in mutated_live["members"].items()
                if isinstance(info, dict) and info.get("paused") is True
            ),
            None,
        )
        if paused_id is not None:
            mutated_live["members"][paused_id]["paused"] = False
            ok_live, detail_live = check_skill_sync(self.skill_text, mutated_live)
            self.assertFalse(ok_live)
            self.assertTrue(detail_live)

    def test_no_obsolete_routing_or_member_hardcoding_outside_managed_block(self) -> None:
        unmanaged_text = _strip_managed_block(self.skill_text)
        forbidden_snippets = [
            "`code`/`script` 走 `codex_rw`",
            "当前 `pm=codex`，`claude` 停用中",
            "由 `xiaolongbao` 主写",
            "由 xiaolongbao 主写",
            "并行派发 `claude` + `codex`",
            "并行派发 claude + codex",
            "`claude` 与 `codex` 定位对等可按额度互换",
        ]
        for snippet in forbidden_snippets:
            self.assertNotIn(snippet, unmanaged_text)

    def test_render_block_contains_markers_and_key_fields(self) -> None:
        rendered = render_team_routing_block(self.team)
        self.assertTrue(rendered.startswith(START_MARKER))
        self.assertTrue(rendered.endswith(END_MARKER))
        self.assertIn("python3 -B tools/sync_code_first_skill.py", rendered)
        self.assertIn("manage.py guide --json", rendered)
        self.assertIn("config/team.json", rendered)
        self.assertIn("额度偏紧成员（省着用）", rendered)
        self.assertIn("主会话 PM 可直接接手（仍须跨家族复核）", rendered)
        self.assertIn("不调度硬边界", rendered)

    def test_detects_low_quota_and_pm_direct_author_drift(self) -> None:
        mutated_quota = copy.deepcopy(self.team)
        if mutated_quota["members"]["deepseek"].get("quota_status") == "low":
            mutated_quota["members"]["deepseek"].pop("quota_status", None)
            mutated_quota["members"]["deepseek"].pop("quota_note", None)
        else:
            mutated_quota["members"]["deepseek"]["quota_status"] = "low"
            mutated_quota["members"]["deepseek"]["quota_note"] = "测试低额度漂移"
        ok_quota, detail_quota = check_skill_sync(self.skill_text, mutated_quota)
        self.assertFalse(ok_quota)
        self.assertIn("deepseek", detail_quota)

        mutated_pm = copy.deepcopy(self.team)
        mutated_pm["policies"]["pm_direct_author_by_main_cli"].pop("agy", None)
        ok_pm, detail_pm = check_skill_sync(self.skill_text, mutated_pm)
        self.assertFalse(ok_pm)
        self.assertIn("agy", detail_pm)


if __name__ == "__main__":
    unittest.main()
