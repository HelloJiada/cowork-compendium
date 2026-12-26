"""Integration tests for the Grok CLI (grok / grok protocol) hub member."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, config, dispatch, gate, monitor, sessions
from cowork.adapters import get_adapter
from cowork.taxonomy import (
    LLM_TASK_KINDS,
    MODEL_CAPABILITIES,
    get_model_capability,
)
from tests._helpers import patch_unpaused_team


def _ndjson_result(text: str, session_id: str, usage: dict | None = None) -> str:
    usage = usage if usage is not None else {
        "inputTokens": 1303,
        "outputTokens": 113,
        "cacheReadTokens": 21888,
    }
    events = [
        {"type": "system", "subtype": "init", "session_id": session_id, "model": "grok-3"},
        {"type": "thinking", "subtype": "delta", "text": "思考中"},
        {"type": "tool_call", "name": "read_file"},
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "中间回答"}]},
            "session_id": session_id,
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": text,
            "session_id": session_id,
            "usage": usage,
        },
    ]
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"


class GrokConfigAndGateTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="antigravity")

    def test_team_member_and_model_capability(self):
        team = config.load_team()
        member = team["members"]["grok"]
        self.assertEqual(member["name"], "Grok")
        self.assertEqual(member["aliases"], ["gork"])
        self.assertEqual(
            member["channel"],
            "grok -p --output-format stream-json（grok_ro 恒只读沙箱；grok_rw 工作区可写沙箱，固定 grok-3 / medium）",
        )
        self.assertEqual(member["family"], "grok")
        self.assertEqual(
            member["reviewer_families"], ["gemini", "gpt", "deepseek", "aws_quick", "doubao", "tencent"]
        )
        cli_cfg = member["cli"]
        self.assertEqual(cli_cfg["executable"], "grok")
        self.assertEqual(cli_cfg["default_path"], "~/.local/bin/grok")
        ro_args = [
            "--sandbox", "read-only",
            "--permission-mode", "dontAsk",
            "--disallowed-tools", "StrReplace,Delete,EditNotebook",
            "--no-memory", "-p",
        ]
        rw_args = [
            "--sandbox", "workspace",
            "--permission-mode", "bypassPermissions",
            "--no-memory", "-p",
        ]
        self.assertEqual(cli_cfg["base_args"], ro_args)
        self.assertEqual(cli_cfg["variants"]["grok_ro"], ro_args)
        self.assertEqual(cli_cfg["variants"]["grok_rw"], rw_args)
        self.assertEqual(cli_cfg["fixed_model"], "grok-3")
        self.assertEqual(cli_cfg["fixed_effort"], "medium")
        self.assertFalse(cli_cfg["dynamic_model"])
        self.assertFalse(cli_cfg["dynamic_effort"])
        self.assertFalse(cli_cfg["always_emit_defaults"])
        self.assertEqual(cli_cfg["effort_levels"], ["medium"])
        self.assertEqual(cli_cfg["worker_effort_levels"], ["medium"])
        self.assertEqual(cli_cfg["default_effort"], "medium")
        expected_kinds = (
            "code", "script", "research", "planning",
            "writing", "novel_writing", "doc_review", "second_opinion",
        )
        self.assertEqual(set(cli_cfg["effort_by_task_kind"]), set(expected_kinds))
        self.assertTrue(all(v == "medium" for v in cli_cfg["effort_by_task_kind"].values()))
        self.assertEqual(
            cli_cfg["pm_recommendation"], {"model": "grok-3", "effort": "medium"}
        )
        self.assertEqual(
            cli_cfg["model_roles"], {"grok-3": "固定模型（256K / medium）"}
        )
        self.assertEqual(cli_cfg["session_binding"], {"protocol": "grok"})
        profiles = cli_cfg["task_profiles"]
        self.assertEqual(len(profiles), 24)
        self.assertIsNone(profiles["local"]["model"])
        self.assertIsNone(profiles["local"]["effort"])
        for key, row in profiles.items():
            if key == "local":
                continue
            with self.subTest(profile=key):
                self.assertEqual(row["model"], "grok-3")
                self.assertEqual(row["effort"], "medium")

        self.assertEqual(team["pm_by_main_cli"]["grok"], "grok")
        self.assertIn("grok", team["review_candidates"])
        self.assertIn("grok", team["members"]["gemini_pi"]["reviewer_families"])
        self.assertIn("grok", team["members"]["aws_quick"]["reviewer_families"])
        for kind in (
            "research", "planning", "writing", "novel_writing",
            "doc_review", "second_opinion",
        ):
            self.assertIn("grok_ro", team["channel_routing"][kind])
        for kind in ("code", "script"):
            self.assertIn("grok_rw", team["channel_routing"][kind])

        self.assertIn("grok-3", MODEL_CAPABILITIES)
        cap = get_model_capability("grok-3")
        self.assertEqual(cap.label, "Grok 3")
        self.assertTrue(cap.reasoning)
        self.assertEqual(cap.supported_effort_levels, ("medium",))
        self.assertEqual(cap.context_window, 256000)
        self.assertIsNone(cap.max_output_tokens)
        self.assertEqual(cap.supported_task_kinds, LLM_TASK_KINDS)
        self.assertEqual(
            cap.source,
            "~/.grok/agent-host/models_cache.json (grok-3, 256k, fixed medium)",
        )

        specs = dispatch._cli_specs(team)
        self.assertEqual(sessions.protocol_for(specs["grok"]), "grok")
        self.assertEqual(sessions.protocol_for(specs["grok_ro"]), "grok")
        self.assertEqual(sessions.protocol_for(specs["grok_rw"]), "grok")
        self.assertEqual(sessions.worker_mode("grok", specs["grok"]), "read-only")
        self.assertEqual(sessions.worker_mode("grok_ro", specs["grok_ro"]), "read-only")
        self.assertEqual(sessions.worker_mode("grok_rw", specs["grok_rw"]), "workspace-write")

    def test_cross_family_reviews_and_self_review_rejection(self):
        self.assertEqual(config.resolve_member_id("grok_ro"), "grok")
        self.assertEqual(config.resolve_member_id("grok_rw"), "grok")
        self.assertEqual(config.resolve_member_id("gork"), "grok")
        for other in ("gemini_pi", "codex", "deepseek", "aws_quick"):
            with self.subTest(author="grok", reviewer=other):
                result = gate.check_role("grok", other)
                self.assertTrue(result["ok"])
                self.assertEqual(result["author"], "grok")
                self.assertEqual(result["reviewer"], other)
            with self.subTest(author=other, reviewer="grok"):
                result = gate.check_role(other, "grok")
                self.assertTrue(result["ok"])
                self.assertEqual(result["author"], other)
                self.assertEqual(result["reviewer"], "grok")
        with self.assertRaisesRegex(ValueError, "author and reviewer must differ"):
            gate.check_role("grok", "grok")


class GrokAdapterTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.team = config.load_team()
        self.specs = dispatch._cli_specs(self.team)
        self.adapter = get_adapter("grok")

    def build(self, member: str, prompt: str = "prompt", **kwargs):
        return dispatch.build_cli_command(
            member, prompt, "/fake/grok",
            team=self.team, _specs=self.specs, **kwargs,
        )

    def test_ro_and_rw_command_shapes(self):
        ro_cmd, ro_meta = self.build(
            "grok_ro", task_kind="research", task_profile="research",
        )
        self.assertEqual(ro_cmd[0], "/fake/grok")
        self.assertEqual(
            ro_cmd,
            [
                "/fake/grok",
                "--sandbox", "read-only",
                "--permission-mode", "dontAsk",
                "--disallowed-tools", "StrReplace,Delete,EditNotebook",
                "--no-memory",
                "--output-format", "stream-json",
                "-p",
                "prompt",
            ],
        )
        self.assertEqual(ro_meta["model"], "grok-3")
        self.assertEqual(ro_meta["effort"], "medium")
        self.assertEqual(ro_meta["effective_effort"], "medium")

        rw_cmd, rw_meta = self.build(
            "grok_rw", task_kind="code", task_profile="development",
        )
        self.assertEqual(
            rw_cmd,
            [
                "/fake/grok",
                "--sandbox", "workspace",
                "--permission-mode", "bypassPermissions",
                "--no-memory",
                "--output-format", "stream-json",
                "-p",
                "prompt",
            ],
        )
        self.assertEqual(rw_meta["model"], "grok-3")
        self.assertEqual(rw_meta["effort"], "medium")
        self.assertNotIn("--disallowed-tools", rw_cmd)

        for command in (ro_cmd, rw_cmd):
            self.assertEqual(command.count("--output-format"), 1)
            self.assertEqual(command.count("-p"), 1)
            self.assertEqual(command[-2:], ["-p", "prompt"])
            self.assertNotIn("--model", command)
            for forbidden in ("--reasoning-effort", "--effort", "--thinking"):
                self.assertNotIn(forbidden, command)
                self.assertFalse(any(token.startswith(forbidden + "=") for token in command))

    def test_explicit_model_effort_and_attach_paths_rejected(self):
        with self.assertRaises(ValueError):
            self.build(
                "grok_ro", model="grok-3",
                task_kind="research", task_profile="research",
            )
        with self.assertRaises(ValueError):
            self.build(
                "grok_ro", effort="medium",
                task_kind="research", task_profile="research",
            )
        with self.assertRaisesRegex(ValueError, "不支持 attach_paths"):
            self.build(
                "grok_ro", task_kind="research", task_profile="research",
                attach_paths=["/tmp/example.txt"],
            )

        # Direct adapter call on a fixed-model spec must still reject explicit model.
        cli_cfg = dict(self.team["members"]["grok"]["cli"])
        cli_cfg.pop("task_profiles", None)
        spec = {
            "member_id": "grok_ro",
            "base_args": list(cli_cfg["base_args"]),
            "cli_cfg": cli_cfg,
        }
        with self.assertRaisesRegex(ValueError, "模型已固定"):
            self.adapter.build_headless_command(
                "grok_ro", "prompt", "/fake/grok", model="grok-3",
                spec=spec, task_kind="research",
            )
        command, meta = self.adapter.build_headless_command(
            "grok_ro", "prompt", "/fake/grok",
            spec=spec, task_kind="research",
        )
        self.assertNotIn("--model", command)
        self.assertEqual(meta["model"], "grok-3")

    def test_resume_and_interactive_command(self):
        cmd, _ = self.build(
            "grok_ro", task_kind="research", task_profile="research",
            session={"protocol": "grok", "resume_session_id": "grok-sess-123"},
        )
        self.assertEqual(cmd[cmd.index("--resume") + 1], "grok-sess-123")
        self.assertEqual(cmd.count("--resume"), 1)
        self.assertEqual(cmd.count("--output-format"), 1)
        self.assertLess(cmd.index("--resume"), cmd.index("--output-format"))
        self.assertEqual(cmd[-2:], ["-p", "prompt"])
        with self.assertRaises(ValueError):
            self.build(
                "grok_ro", task_kind="research", task_profile="research",
                session={"protocol": "grok", "resume_session_id": "bad/id"},
            )

        self.assertEqual(
            self.adapter.assemble_command(
                executable="/fake/grok",
                base_args=["--sandbox", "read-only", "-p"],
                flags=["--duplicate"],
                session_flags=["--output-format", "stream-json", "--output-format", "text"],
                prompt="prompt",
            ),
            [
                "/fake/grok",
                "--sandbox", "read-only",
                "--duplicate",
                "--output-format", "stream-json",
                "-p", "prompt",
            ],
        )

        self.assertEqual(
            self.adapter.build_interactive_command(
                executable="/fake/grok", meta={}, cwd="/tmp/proj",
                session_id="grok-sess-123", resume=True,
            ),
            "cd -- /tmp/proj && exec /fake/grok --sandbox read-only "
            "--permission-mode dontAsk --disallowed-tools StrReplace,Delete,EditNotebook "
            "--no-memory --resume grok-sess-123",
        )
        self.assertEqual(
            self.adapter.build_interactive_command(
                executable="/fake/grok",
                meta={"member": "grok_ro", "mode": "read-only"},
                cwd="/tmp/my proj",
                session_id="grok-sess-123", resume=False,
            ),
            "cd -- '/tmp/my proj' && exec /fake/grok --sandbox read-only "
            "--permission-mode dontAsk --disallowed-tools StrReplace,Delete,EditNotebook "
            "--no-memory",
        )
        self.assertEqual(
            self.adapter.build_interactive_command(
                executable="/fake/grok",
                meta={"member": "grok_rw", "mode": "workspace-write"},
                cwd="/tmp/proj",
                session_id="grok-sess-123", resume=True,
            ),
            "cd -- /tmp/proj && exec /fake/grok --sandbox workspace "
            "--permission-mode bypassPermissions --no-memory --resume grok-sess-123",
        )
        self.assertEqual(
            self.adapter.build_interactive_command(
                executable="/fake/grok", meta={"member": "grok_rw"},
                cwd="/tmp/proj", session_id="grok-sess-123", resume=False,
            ),
            "cd -- /tmp/proj && exec /fake/grok --sandbox workspace "
            "--permission-mode bypassPermissions --no-memory",
        )
        self.assertEqual(
            self.adapter.build_interactive_command(
                executable="/fake/grok", meta={"mode": "workspace-write"},
                cwd="/tmp/proj", session_id="grok-sess-123", resume=False,
            ),
            "cd -- /tmp/proj && exec /fake/grok --sandbox workspace "
            "--permission-mode bypassPermissions --no-memory",
        )
        for conflicting in (
            {"member": "grok_ro", "mode": "workspace-write"},
            {"member": "grok", "mode": "workspace-write"},
            {"member": "grok_rw", "mode": "read-only"},
        ):
            with self.subTest(meta=conflicting), self.assertRaisesRegex(
                ValueError, "成员与读写模式冲突"
            ):
                self.adapter.build_interactive_command(
                    executable="/fake/grok", meta=conflicting,
                    cwd="/tmp/proj", session_id="grok-sess-123", resume=True,
                )

    def test_parse_grok_output_ndjson_assistant_single_and_usage(self):
        ndjson = "\n".join([
            "noise line that is not json",
            json.dumps({"type": "system", "subtype": "init", "session_id": "grok-sess-abc", "model": "grok-3"}),
            json.dumps({"type": "thinking", "subtype": "delta", "text": "思考"}),
            json.dumps({"type": "tool_call", "name": "read_file"}),
            json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "草稿"}]},
                "session_id": "grok-sess-abc",
            }),
            json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "最终回答",
                "session_id": "grok-sess-abc",
                "usage": {
                    "inputTokens": 1303,
                    "outputTokens": 113,
                    "cacheReadTokens": 21888,
                },
            }),
        ])
        parsed = sessions.parse_grok_output(ndjson)
        self.assertEqual(parsed["session_id"], "grok-sess-abc")
        self.assertEqual(parsed["text"], "最终回答")
        self.assertIsNone(parsed["error"])
        self.assertEqual(
            parsed["usage"],
            {
                "input_tokens": 1303,
                "output_tokens": 113,
                "cache_read_input_tokens": 21888,
                "_input_excludes_cache": True,
            },
        )
        self.assertEqual(
            self.adapter.parse_headless_output(ndjson, sessions=sessions),
            sessions.parse_grok_output(ndjson),
        )

        assistant_only = "\n".join([
            json.dumps({
                "type": "assistant",
                "sessionId": "grok-sess-asst",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "第一段"},
                        {"type": "thinking", "text": "忽略"},
                        {"type": "text", "text": "第二段"},
                    ],
                },
            }),
        ])
        parsed = sessions.parse_grok_output(assistant_only)
        self.assertEqual(parsed["session_id"], "grok-sess-asst")
        self.assertEqual(parsed["text"], "第一段\n第二段")
        self.assertIsNone(parsed["usage"])
        self.assertIsNone(parsed["error"])

        single = json.dumps({
            "type": "result",
            "result": "单条结果",
            "sessionId": "grok-sess-single",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_input_tokens": 7,
            },
        }, indent=2)
        parsed = sessions.parse_grok_output(single)
        self.assertEqual(parsed["session_id"], "grok-sess-single")
        self.assertEqual(parsed["text"], "单条结果")
        self.assertEqual(
            parsed["usage"],
            {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_input_tokens": 7,
                "_input_excludes_cache": True,
            },
        )

        hint = sessions.parse_grok_output("not json", session_id_hint="grok-hint")
        self.assertEqual(hint["session_id"], "grok-hint")
        self.assertEqual(hint["text"], "")

    def test_parse_grok_output_error_events(self):
        result_error = json.dumps({
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "session_id": "grok-err-1",
            "error": "model rejected request",
            "result": "model rejected request",
        })
        parsed = sessions.parse_grok_output(result_error)
        self.assertEqual(parsed["session_id"], "grok-err-1")
        self.assertIsNotNone(parsed["error"])
        self.assertIn("model rejected request", parsed["error"])

        type_error = json.dumps({
            "type": "error",
            "session_id": "grok-err-2",
            "message": {"text": "daemon unavailable"},
        })
        parsed = sessions.parse_grok_output(type_error)
        self.assertEqual(parsed["session_id"], "grok-err-2")
        self.assertIn("daemon unavailable", parsed["error"])

    def test_parse_grok_output_result_priority_and_interrupted_assistant_accumulation(self):
        # 1. When result has valid usage, take the LAST result's usage (do not sum assistant + result)
        with_results = "\n".join([
            json.dumps({
                "type": "assistant",
                "session_id": "grok-u-1",
                "message": {"id": "m1", "role": "assistant", "content": "step 1"},
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 200, "output_tokens": 20},
            }),
            json.dumps({
                "type": "result",
                "session_id": "grok-u-1",
                "result": "sub-turn",
                "usage": {"input_tokens": 110, "cache_read_input_tokens": 200, "output_tokens": 25},
            }),
            json.dumps({
                "type": "result",
                "session_id": "grok-u-1",
                "result": "final summary",
                "usage": {"input_tokens": 180, "cache_read_input_tokens": 500, "output_tokens": 60},
            }),
        ])
        parsed_res = sessions.parse_grok_output(with_results)
        self.assertEqual(parsed_res["text"], "final summary")
        self.assertEqual(parsed_res["usage"], {
            "input_tokens": 180,
            "cache_read_input_tokens": 500,
            "output_tokens": 60,
            "_input_excludes_cache": True,
        })

        # 2. Interrupted stream without result usage: accumulate non-duplicate assistant events
        assistant_line_1 = json.dumps({
            "type": "assistant",
            "session_id": "grok-u-2",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "part 1"}]},
            "usage": {"inputTokens": 100, "cacheReadTokens": 300, "outputTokens": 15},
        })
        assistant_line_2_partial = json.dumps({
            "type": "assistant",
            "session_id": "grok-u-2",
            "message": {"id": "msg-2", "role": "assistant", "content": [{"type": "text", "text": "part"}]},
            "usage": {"inputTokens": 120, "cacheReadTokens": 400, "outputTokens": 5},
        })
        assistant_line_2_final = json.dumps({
            "type": "assistant",
            "session_id": "grok-u-2",
            "message": {"id": "msg-2", "role": "assistant", "content": [{"type": "text", "text": "part 2"}]},
            "usage": {"inputTokens": 120, "cacheReadTokens": 400, "outputTokens": 25},
        })
        interrupted = "\n".join([
            assistant_line_1,
            assistant_line_1,  # exact duplicate line must not double-count
            assistant_line_2_partial,
            assistant_line_2_final,  # same message.id updates in-place instead of double-counting
            json.dumps({"type": "error", "session_id": "grok-u-2", "error": "stream interrupted"}),
        ])
        parsed_int = sessions.parse_grok_output(interrupted)
        self.assertEqual(parsed_int["session_id"], "grok-u-2")
        self.assertEqual(parsed_int["text"], "part 2")
        self.assertEqual(parsed_int["error"], "stream interrupted")
        self.assertEqual(parsed_int["usage"], {
            "input_tokens": 220,
            "cache_read_input_tokens": 700,
            "output_tokens": 40,
            "_input_excludes_cache": True,
        })

    def test_monitor_grok_summaries_and_session_ids(self):
        cases = [
            (
                {"type": "system", "subtype": "init", "session_id": "grok-mon-1", "model": "grok-3"},
                "system:init",
                "grok-mon-1",
            ),
            (
                {"type": "thinking", "subtype": "delta", "text": "思考中"},
                "思考中",
                None,
            ),
            (
                {"type": "tool_call", "name": "read_file"},
                "tool:read_file",
                None,
            ),
            (
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "回答正文"}]},
                    "session_id": "grok-mon-1",
                },
                "回答正文",
                "grok-mon-1",
            ),
            (
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "最终结果",
                    "session_id": "grok-mon-1",
                },
                "最终结果",
                "grok-mon-1",
            ),
        ]
        for obj, expected_summary, expected_sid in cases:
            with self.subTest(type=obj["type"]):
                summary, session_id = monitor.summarize_stream_line(
                    "grok_ro", json.dumps(obj, ensure_ascii=False),
                )
                self.assertIn(expected_summary, summary or "")
                self.assertEqual(session_id, expected_sid)
        summary, session_id = monitor.summarize_stream_line(
            "grok_rw",
            json.dumps({"type": "result", "is_error": True, "error": "沙箱拒绝", "session_id": "grok-mon-2"}),
        )
        self.assertIn("沙箱拒绝", summary or "")
        self.assertEqual(session_id, "grok-mon-2")
        self.assertEqual(monitor.summarize_stream_line("grok", "noise"), (None, None))


class GrokDispatchResumeTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = str(Path(self.tmp.name).resolve())

    def test_dispatch_persists_session_and_usage_then_resumes(self):
        commands = []

        def fake_run(command, **kwargs):
            commands.append(list(command))
            if len(commands) == 1:
                stdout = _ndjson_result("首轮结论", "grok-sess-e2e-1")
            else:
                stdout = _ndjson_result("续接结论", "grok-sess-e2e-1")
            return subprocess.CompletedProcess(command, 0, stdout, "")

        options = dict(
            cwd=self.cwd,
            reviewer="deepseek",
            task_kind="research",
            task_profile="research",
            task_id="grok-task-1",
            terminal=False,
            main_cli="codex",
            main_session_id="grok-main-1",
        )
        with patch.object(dispatch, "resolve_bin", return_value="/fake/grok"), \
             patch.object(dispatch.subprocess, "run", side_effect=fake_run) as run:
            first = dispatch.dispatch_cli("grok_ro", "第一轮调研", **options)
            second = dispatch.dispatch_cli("grok_ro", "第二轮续接", **options)

        self.assertEqual(run.call_count, 2)
        self.assertIn("首轮结论", first)
        self.assertIn("[session_id: grok-sess-e2e-1]", first)
        self.assertIn("续接结论", second)
        self.assertIn("[session_id: grok-sess-e2e-1]", second)

        first_cmd, second_cmd = commands
        self.assertEqual(first_cmd[0], "/fake/grok")
        self.assertEqual(
            first_cmd[:10],
            [
                "/fake/grok",
                "--sandbox", "read-only",
                "--permission-mode", "dontAsk",
                "--disallowed-tools", "StrReplace,Delete,EditNotebook",
                "--no-memory",
                "--output-format", "stream-json",
            ],
        )
        self.assertEqual(first_cmd[-2:], ["-p", "第一轮调研"])
        self.assertNotIn("--resume", first_cmd)
        self.assertEqual(first_cmd.count("--output-format"), 1)
        self.assertNotIn("--reasoning-effort", first_cmd)
        self.assertNotIn("--effort", first_cmd)

        self.assertIn("--resume", second_cmd)
        self.assertEqual(second_cmd[second_cmd.index("--resume") + 1], "grok-sess-e2e-1")
        self.assertEqual(second_cmd.count("--resume"), 1)
        self.assertEqual(second_cmd.count("--output-format"), 1)
        self.assertLess(second_cmd.index("--resume"), second_cmd.index("--output-format"))
        self.assertEqual(second_cmd[-2:], ["-p", "第二轮续接"])

        record = sessions.get_task_session("grok-task-1", worker="grok_ro")
        self.assertIsNotNone(record)
        self.assertEqual(record["protocol"], "grok")
        self.assertEqual(record["session_id"], "grok-sess-e2e-1")
        self.assertEqual(record["model"], "grok-3")
        self.assertEqual(record["effort"], "medium")
        self.assertEqual(record["worker_member"], "grok")
        self.assertEqual(record["last_usage"]["input_tokens"], 1303)
        self.assertEqual(record["last_usage"]["output_tokens"], 113)
        self.assertEqual(record["last_usage"]["cache_read_input_tokens"], 21888)
        self.assertTrue(record["last_usage"]["_input_excludes_cache"])

    def test_resume_task_opens_grok_tui_with_resume(self):
        sessions.record_task_session(
            "grok-resume-1",
            member="grok_ro",
            worker_member="grok",
            protocol="grok",
            mode="read-only",
            cwd=self.cwd,
            session_id="grok-sess-resume-1",
            model="grok-3",
            effort="medium",
            status="completed",
        )
        with patch.object(dispatch, "resolve_bin", return_value="/fake/grok"):
            result = cli.resume_task("grok-resume-1", dry_run=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["protocol"], "grok")
        self.assertEqual(
            result["command"],
            f"cd -- {self.cwd} && exec /fake/grok --sandbox read-only "
            "--permission-mode dontAsk --disallowed-tools StrReplace,Delete,EditNotebook "
            "--no-memory --resume grok-sess-resume-1",
        )

    def test_resume_task_grok_rw_uses_workspace_sandbox(self):
        sessions.record_task_session(
            "grok-resume-rw-1",
            member="grok_rw",
            worker_member="grok",
            protocol="grok",
            mode="workspace-write",
            cwd=self.cwd,
            session_id="grok-sess-resume-rw-1",
            model="grok-3",
            effort="medium",
            status="completed",
        )
        with patch.object(dispatch, "resolve_bin", return_value="/fake/grok"):
            result = cli.resume_task("grok-resume-rw-1", dry_run=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["protocol"], "grok")
        self.assertEqual(
            result["command"],
            f"cd -- {self.cwd} && exec /fake/grok --sandbox workspace "
            "--permission-mode bypassPermissions --no-memory --resume grok-sess-resume-rw-1",
        )


if __name__ == "__main__":
    unittest.main()
