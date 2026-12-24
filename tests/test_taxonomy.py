import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, config, dispatch, gate
from cowork.taxonomy import (
    MODEL_CAPABILITIES,
    ROLE_SPECS,
    TASK_GROUPS,
    TASK_SPECS,
    Role,
    TaskGroup,
    TaskKind,
    get_model_capability,
    known_kinds,
    parse_task_kind,
    resolve_effort_with_clamp,
    taxonomy_payload,
    validate_model_capability,
)
from tests._helpers import patch_unpaused_team


class TaxonomyTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_roles_have_complete_duties(self):
        self.assertEqual(set(ROLE_SPECS), set(Role))
        for role, spec in ROLE_SPECS.items():
            with self.subTest(role=role):
                self.assertEqual(spec.role, role)
                self.assertTrue(spec.label.strip())
                self.assertTrue(spec.responsibility.strip())
                self.assertTrue(spec.duties)
                self.assertTrue(spec.prohibitions)
                for line in (*spec.duties, *spec.prohibitions):
                    self.assertTrue(line.strip())

    def test_task_specs_cover_enum_groups(self):
        self.assertEqual(set(TASK_SPECS), set(TaskKind))
        grouped = {kind for kinds in TASK_GROUPS.values() for kind in kinds}
        self.assertEqual(grouped, set(TaskKind))
        for group, kinds in TASK_GROUPS.items():
            self.assertTrue(kinds)
            for kind in kinds:
                with self.subTest(group=group, kind=kind):
                    spec = TASK_SPECS[kind]
                    self.assertEqual(spec.kind, kind)
                    self.assertEqual(spec.group, group)
                    self.assertTrue(spec.label.strip())
                    self.assertTrue(spec.responsibility.strip())
        labels = [spec.label for spec in TASK_SPECS.values()]
        self.assertEqual(len(labels), len(set(labels)))

    def test_team_task_kinds_match_taxonomy(self):
        team = config.load_team()
        expected = {
            group.value: [kind.value for kind in kinds]
            for group, kinds in TASK_GROUPS.items()
        }
        self.assertEqual(team["task_kinds"], expected)
        self.assertEqual(set(gate.KINDS), known_kinds())
        for group in TaskGroup:
            self.assertEqual(set(gate.get_kinds(group.value)), known_kinds(group))
        self.assertEqual(gate.get_kinds("unknown"), frozenset())

    def test_parse_task_kind(self):
        self.assertEqual(parse_task_kind(" novel_writing "), TaskKind.NOVEL_WRITING)
        for value in (None, "", "  ", "short_story", 42):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_task_kind(value)

    def test_rejects_task_kinds_not_matching_enum(self):
        team = config.load_team()
        cases = [
            {**team["task_kinds"], "local_cli": ["writing"]},
            {**team["task_kinds"], "extra": ["writing"]},
            {**team["task_kinds"], "code": ["code", "code", "deterministic"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for groups in cases:
                with self.subTest(groups=groups):
                    path.write_text(json.dumps({**team, "task_kinds": groups}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "task_kinds"):
                        config.load_team(path)

    def test_novel_writing_routes_to_medium_for_gemini_pi(self):
        cmd, meta = dispatch.build_cli_command(
            "gemini_pi", "写一章小说", "/fake/gemini_pi", task_kind="novel_writing", task_profile="document"
        )
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-pro")
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")
        self.assertEqual(meta["effort"], "medium (auto:document)")
        cmd, meta = dispatch.build_cli_command(
            "gemini_pi", "写一段文案", "/fake/gemini_pi", task_kind="writing", task_profile="document"
        )
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")
        self.assertEqual(meta["effort"], "medium (auto:document)")

    def test_novel_writing_uses_text_channel_and_all_members_map_it(self):
        self.assertEqual(gate.check_dispatch(task_kind="novel_writing", channel="local_cli"), {"ok": True})
        team = config.load_team()
        for ident in ("agy_worker", "claude", "codex", "deepseek", "gemini_pi", "aws_quick", "grok"):
            cli_cfg = team["members"][ident]["cli"]
            with self.subTest(member=ident):
                self.assertIn("novel_writing", cli_cfg["effort_by_task_kind"])
                if "model_by_task_kind" in cli_cfg:
                    self.assertIn("novel_writing", cli_cfg["model_by_task_kind"])
        self.assertEqual(
            team["channel_routing"]["novel_writing"],
            ["gemini_pi", "agy_ro", "doubao_ro", "aws_quick", "grok_ro"],
        )

    def test_taxonomy_cli(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["taxonomy", "--json"]), 0)
        data = json.loads(output.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual({row["role"] for row in data["roles"]}, {role.value for role in Role})
        self.assertEqual({row["kind"] for row in data["tasks"]}, {kind.value for kind in TaskKind})
        self.assertEqual(data, {"ok": True, **taxonomy_payload()})
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["taxonomy"]), 0)
        self.assertIn("novel_writing", output.getvalue())


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_every_configured_model_has_capability(self):
        team = config.load_team()
        models = set()
        for member in team["members"].values():
            for channel_cfg in (member.get("cli") or {}, member.get("web") or {}):
                for key in ("fixed_model", "default_model"):
                    if channel_cfg.get(key):
                        models.add(channel_cfg[key])
                models.update(channel_cfg.get("allowed_models") or [])
                models.update((channel_cfg.get("model_by_task_kind") or {}).values())
                models.update((channel_cfg.get("model_roles") or {}).keys())
                for key, value in (channel_cfg.get("long_context_models") or {}).items():
                    models.update((key, value))
                for row in (channel_cfg.get("task_profiles") or {}).values():
                    if row.get("model"):
                        models.add(row["model"])
        self.assertEqual(models, set(MODEL_CAPABILITIES))
        for model_id, cap in MODEL_CAPABILITIES.items():
            with self.subTest(model=model_id):
                self.assertEqual(cap.model_id, model_id)
                self.assertTrue(cap.label.strip())
                self.assertTrue(cap.source.strip())
                if not cap.reasoning:
                    self.assertEqual(cap.supported_effort_levels, ())
                else:
                    self.assertTrue(cap.supported_effort_levels)
                self.assertIsInstance(cap.supported_task_kinds, frozenset)
                self.assertTrue(cap.supported_task_kinds)
        self.assertTrue(get_model_capability("gemini-flash").reasoning is False)
        self.assertEqual(
            get_model_capability("gemini-pro").supported_effort_levels,
            ("minimal", "low", "medium"),
        )
        with self.assertRaisesRegex(ValueError, "未知模型"):
            get_model_capability("not-a-model")

    def test_capability_validation_rejects_unknown_and_non_reasoning(self):
        with self.assertRaisesRegex(ValueError, "非推理模型"):
            validate_model_capability("gemini-flash", effort="low")
        with self.assertRaisesRegex(ValueError, "不支持思考深度"):
            validate_model_capability("gemini-pro", effort="high")
        with self.assertRaisesRegex(ValueError, "不支持任务类型"):
            validate_model_capability("gemini-pro", task_kind="deterministic")
        # Web-first task kinds are left to the channel gate at dispatch time.
        self.assertEqual(validate_model_capability("gemini-pro", task_kind="image").model_id, "gemini-pro")

    def test_config_rejects_undeclared_model_or_unsupported_route(self):
        team = config.load_team()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            bad_route = json.loads(json.dumps(team))
            bad_route["members"]["gemini_pi"]["cli"]["model_by_task_kind"]["writing"] = "gemini-flash"
            path.write_text(json.dumps(bad_route), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "不支持思考深度"):
                config.load_team(path)
            bad_model = json.loads(json.dumps(team))
            bad_model["members"]["gemini_pi"]["cli"]["allowed_models"].append("gemini-unknown")
            path.write_text(json.dumps(bad_model), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "未知模型"):
                config.load_team(path)
            bad_kind = json.loads(json.dumps(team))
            bad_kind["members"]["claude"]["cli"]["model_by_task_kind"]["image"] = "gpt-5"
            path.write_text(json.dumps(bad_kind), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "不支持任务类型"):
                config.load_team(path)

    def test_effort_resolution_rejects_gap_and_reports_clamp(self):
        deepseek = get_model_capability("deepseek-reasoner")
        self.assertEqual(resolve_effort_with_clamp(deepseek, "high", ("off", "low", "high")), ("high", None))
        self.assertEqual(
            resolve_effort_with_clamp(deepseek, "max", ("off", "low", "high")),
            ("high", "max"),
        )
        with self.assertRaisesRegex(ValueError, "不支持思考深度"):
            resolve_effort_with_clamp(deepseek, "medium", ("off", "low", "high"))
        pro = get_model_capability("gemini-pro")
        self.assertEqual(
            resolve_effort_with_clamp(pro, "high", ("minimal", "low", "medium")),
            ("medium", "high"),
        )

    def test_worker_route_clamps_explicitly_and_never_silently_lowers(self):
        cmd, meta = dispatch.build_cli_command(
            "gemini_pi", "写一章小说", "/fake/gemini_pi",
            task_kind="novel_writing", task_profile="document", difficulty="max",
        )
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")
        self.assertEqual(meta["effort_requested"], "max")
        self.assertEqual(meta["effort_clamped"], "max->medium")
        self.assertIn("(clamped:max->medium; auto:document)", meta["effort"])
        cmd, meta = dispatch.build_deepseek_command(
            "/fake", task_kind="code", task_profile="development", difficulty="max", risk="xhigh",
        )
        self.assertEqual(Path(cmd[cmd.index("--patch") + 1]).name, "high.yml")
        self.assertEqual(meta["effort_clamped"], "max->high")
        with self.assertRaisesRegex(ValueError, "不支持思考深度"):
            dispatch.build_deepseek_command("/fake", task_kind="code", task_profile="development", difficulty="medium")
        with self.assertRaisesRegex(ValueError, "非推理模型"):
            dispatch.build_cli_command(
                "gemini_pi", "文案", "/fake/gemini_pi",
                task_kind="writing", task_profile="copy", difficulty="low",
            )
        cmd, meta = dispatch.build_cli_command(
            "gemini_pi", "文案", "/fake/gemini_pi",
            task_kind="writing", task_profile="copy",
        )
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-flash")
        self.assertNotIn("--thinking", cmd)
        self.assertEqual(meta["effort"], "unsupported")

    def test_prompt_budget_fails_fast(self):
        cap = get_model_capability("gemini-pro")
        with self.assertRaisesRegex(ValueError, "上下文窗口预算"):
            dispatch.build_cli_command(
                "gemini_pi", "x" * (cap.context_window + 1), "/fake/gemini_pi",
                task_kind="writing", task_profile="document",
            )


if __name__ == "__main__":
    unittest.main()
