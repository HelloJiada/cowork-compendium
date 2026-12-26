"""Unit tests for the pluginized CLI protocol adapters (Phase 3B)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config, dispatch
from cowork.adapters import (
    ADAPTERS,
    AgyAdapter,
    ClaudeAdapter,
    CodexAdapter,
    DeepSeekAdapter,
    GrokAdapter,
    DoubaoAdapter,
    CodeBuddyAdapter,
    PiAdapter,
    QuickAdapter,
    ProviderAdapter,
    get_adapter,
    list_adapters,
    supported_protocols,
)
from cowork.adapters import agy as agy_mod
from cowork.adapters import base as base_mod
from cowork.adapters import claude as claude_mod
from cowork.adapters import codex as codex_mod
from cowork.adapters import deepseek as deepseek_mod
from cowork.adapters import pi as pi_mod
from tests._helpers import patch_unpaused_team


class AdapterRegistryTests(unittest.TestCase):
    def test_registry_contains_all_seven_protocols(self):
        self.assertEqual(
            set(ADAPTERS),
            {"codex", "deepseek", "pi", "claude", "agy", "quick", "grok", "doubao", "codebuddy"},
        )
        self.assertEqual(set(supported_protocols()), set(ADAPTERS))
        self.assertEqual(set(list_adapters()), set(ADAPTERS))
        self.assertIsInstance(ADAPTERS["codex"], CodexAdapter)
        self.assertIsInstance(ADAPTERS["deepseek"], DeepSeekAdapter)
        self.assertIsInstance(ADAPTERS["pi"], PiAdapter)
        self.assertIsInstance(ADAPTERS["claude"], ClaudeAdapter)
        self.assertIsInstance(ADAPTERS["agy"], AgyAdapter)
        self.assertIsInstance(ADAPTERS["quick"], QuickAdapter)
        self.assertIsInstance(ADAPTERS["grok"], GrokAdapter)
        self.assertIsInstance(ADAPTERS["doubao"], DoubaoAdapter)
        self.assertIsInstance(ADAPTERS["codebuddy"], CodeBuddyAdapter)
        for protocol, adapter in ADAPTERS.items():
            self.assertIsInstance(adapter, ProviderAdapter)
            self.assertEqual(adapter.protocol, protocol)
            self.assertIs(get_adapter(protocol), adapter)

    def test_provider_adapter_is_abstract(self):
        with self.assertRaises(TypeError):
            ProviderAdapter()  # type: ignore[abstract]

    def test_unknown_protocol_raises_clear_value_error(self):
        for protocol in ("unknown", "", None, 42):
            with self.subTest(protocol=protocol), self.assertRaises(ValueError) as ctx:
                get_adapter(protocol)  # type: ignore[arg-type]
            self.assertIn("不支持的 CLI 协议", str(ctx.exception))

    def test_importing_adapters_does_not_import_dispatch(self):
        code = (
            "import sys\n"
            "import cowork.adapters\n"
            "assert 'cowork.dispatch' not in sys.modules\n"
            "assert cowork.adapters.get_adapter('codex').protocol == 'codex'\n"
            "print('OK')\n"
        )
        env = dict(os.environ, PYTHONPATH=str(SRC))
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)


class AdapterTestBase(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="codex")
        self.team = config.load_team()
        self.team["pm"] = "codex"
        self.team["dispatch_prompts"]["member_prefixes"] = {}
        self.specs = dispatch._cli_specs(self.team)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def build(self, protocol: str, member: str, prompt: str = "prompt", **kwargs):
        spec = self.specs[member]
        return get_adapter(protocol).build_headless_command(
            member, prompt, "/fake/bin", spec=spec, sessions=dispatch.sessions, **kwargs,
        )


class HeadlessCommandTests(AdapterTestBase):
    def test_codex_headless_and_resume_shape_matches_dispatch(self):
        command, meta = self.build(
            "codex", "codex_ro", "PROMPT", task_kind="code", task_profile="development",
        )
        dispatched, dispatched_meta = dispatch.build_cli_command(
            "codex_ro", "PROMPT", "/fake/bin", team=self.team, _specs=self.specs,
            task_kind="code", task_profile="development",
        )
        self.assertEqual(command, dispatched)
        self.assertEqual(meta, dispatched_meta)
        self.assertEqual(command[:5], [
            "/fake/bin", "exec", "--skip-git-repo-check", "--sandbox", "read-only",
        ])
        self.assertEqual(command[-5:], [
            "-m", "gpt-5", "-c", 'model_reasoning_effort="medium"', "PROMPT",
        ])

        session = {"protocol": "codex", "output_file": "/tmp/codex-out.txt",
                   "resume_session_id": "11111111-1111-4111-8111-111111111111"}
        resumed, _ = self.build(
            "codex", "codex_ro", "PROMPT", task_kind="code", task_profile="development",
            session=session,
        )
        self.assertEqual(resumed[:3], ["/fake/bin", "exec", "resume"])
        self.assertNotIn("--sandbox", resumed)
        self.assertIn('sandbox_mode="read-only"', resumed)
        self.assertEqual(resumed[resumed.index("-o") + 1], "/tmp/codex-out.txt")
        self.assertIn("11111111-1111-4111-8111-111111111111", resumed)
        self.assertEqual(resumed[-1], "PROMPT")

        fresh, _ = self.build(
            "codex", "codex_ro", "PROMPT", task_kind="code", task_profile="development",
            session={"protocol": "codex", "output_file": "/tmp/out"},
        )
        self.assertIn("--json", fresh)
        self.assertNotIn("exec resume", " ".join(fresh))

    def test_codex_errors(self):
        with self.assertRaisesRegex(ValueError, "prompt"):
            self.build("codex", "codex_ro", "   ", task_kind="code", task_profile="development")
        with self.assertRaisesRegex(ValueError, "prompt"):
            self.build("codex", "codex_ro", "-flag", task_kind="code", task_profile="development")
        with self.assertRaisesRegex(ValueError, "output_file"):
            self.build(
                "codex", "codex_ro", "p", task_kind="code", task_profile="development",
                session={"protocol": "codex"},
            )
        with self.assertRaisesRegex(ValueError, "output_file"):
            self.build(
                "codex", "codex_ro", "p", task_kind="code", task_profile="development",
                session={"protocol": "codex", "output_file": "bad\npath"},
            )
        with self.assertRaisesRegex(ValueError, "不支持的会话绑定协议"):
            self.build(
                "codex", "codex_ro", "p", task_kind="code", task_profile="development",
                session={"protocol": "bogus", "output_file": "/tmp/out"},
            )
        with self.assertRaises(ValueError):
            self.build(
                "codex", "codex_ro", "p", task_kind="code", task_profile="development",
                session={"protocol": "codex", "output_file": "/tmp/out", "resume_session_id": "bad/id"},
            )

    def test_claude_headless_scope_and_session_shapes(self):
        command, _ = self.build(
            "claude", "claude", "prompt", task_kind="code", task_profile="script",
            add_dirs=["/tmp"], allowed_tools=["Read"],
        )
        self.assertEqual(command[-10:], [
            "--model", "gpt-5", "--effort", "low",
            "--add-dir", "/tmp", "--allowedTools", "Read", "--", "prompt",
        ])
        dispatched, _ = dispatch.build_cli_command(
            "claude", "prompt", "/fake/bin", team=self.team, _specs=self.specs,
            task_kind="code", task_profile="script", add_dirs=["/tmp"], allowed_tools=["Read"],
        )
        self.assertEqual(command, dispatched)

        adb, _ = self.build("claude", "claude_adb", "prompt", task_kind="code", task_profile="development")
        self.assertIn("--allowedTools", adb)
        self.assertEqual(adb[-2:], ["--", "prompt"])

        cid = "22222222-2222-4222-8222-222222222222"
        fresh, _ = self.build(
            "claude", "claude", "prompt", task_kind="code", task_profile="development",
            session={"protocol": "claude", "new_session_id": cid},
        )
        self.assertIn("--session-id", fresh)
        self.assertIn(cid, fresh)
        resumed, _ = self.build(
            "claude", "claude", "prompt", task_kind="code", task_profile="development",
            session={"protocol": "claude", "resume_session_id": cid},
        )
        self.assertIn("--resume", resumed)
        self.assertNotIn("--session-id", resumed)

    def test_claude_scope_and_session_validation(self):
        for name in ("add_dirs", "allowed_tools"):
            with self.assertRaisesRegex(ValueError, "必须是序列"):
                self.build(
                    "claude", "claude", "p", task_kind="code", task_profile="development",
                    **{name: "Read"},
                )
            for bad in ("", " ", "-bad", "a\nb", "a\x7fb"):
                with self.subTest(name=name, bad=bad), self.assertRaisesRegex(ValueError, "无效值"):
                    self.build(
                        "claude", "claude", "p", task_kind="code", task_profile="development",
                        **{name: [bad]},
                    )
        with self.assertRaisesRegex(ValueError, "Path"):
            self.build(
                "claude", "claude", "p", task_kind="code", task_profile="development",
                add_dirs=[123],
            )
        with self.assertRaisesRegex(ValueError, "字符串"):
            self.build(
                "claude", "claude", "p", task_kind="code", task_profile="development",
                allowed_tools=[123],
            )
        with self.assertRaisesRegex(ValueError, "--allowedTools"):
            self.build(
                "claude", "claude_adb", "p", task_kind="code", task_profile="development",
                allowed_tools=["Read"],
            )
        with self.assertRaisesRegex(ValueError, "不支持 add_dirs"):
            self.build(
                "codex", "codex_ro", "p", task_kind="code", task_profile="development",
                add_dirs=["/tmp"],
            )
        with self.assertRaisesRegex(ValueError, "new_session_id"):
            self.build(
                "claude", "claude", "p", task_kind="code", task_profile="development",
                session={"protocol": "claude"},
            )
        with self.assertRaises(ValueError):
            self.build(
                "claude", "claude", "p", task_kind="code", task_profile="development",
                session={"protocol": "claude", "new_session_id": "bad/id"},
            )

    def test_pi_headless_and_session_shapes(self):
        cid = "44444444-4444-4444-8444-444444444444"
        command, meta = self.build(
            "pi", "gemini_pi", "prompt", task_kind="research", task_profile="research",
            session={"protocol": "pi", "new_session_id": cid},
        )
        dispatched, dispatched_meta = dispatch.build_cli_command(
            "gemini_pi", "prompt", "/fake/bin", team=self.team, _specs=self.specs,
            task_kind="research", task_profile="research",
            session={"protocol": "pi", "new_session_id": cid},
        )
        self.assertEqual(command, dispatched)
        self.assertEqual(meta, dispatched_meta)
        self.assertEqual(command[0], "/fake/bin")
        self.assertEqual(command[command.index("--thinking") + 1], "medium")
        self.assertIn("--mode", command)
        self.assertIn("json", command)
        self.assertIn("--print", command)

        fresh, _ = self.build(
            "pi", "gemini_pi", "prompt", task_kind="research", task_profile="research",
            session={"protocol": "pi", "new_session_id": cid},
        )
        self.assertEqual(fresh[fresh.index("--session-id") + 1], cid)
        resumed, _ = self.build(
            "pi", "gemini_pi", "prompt", task_kind="research", task_profile="research",
            session={"protocol": "pi", "resume_session_id": cid, "resume_file": "/tmp/s.jsonl"},
        )
        self.assertEqual(resumed[resumed.index("--session") + 1], "/tmp/s.jsonl")
        self.assertNotIn("--session-id", resumed)
        with self.assertRaisesRegex(ValueError, "new_session_id"):
            self.build(
                "pi", "gemini_pi", "prompt", task_kind="research", task_profile="research",
                session={"protocol": "pi"},
            )

    def test_pi_gemini_auto_has_no_thinking_and_unsupported_meta(self):
        command, meta = self.build(
            "pi", "gemini_pi", "prompt", task_kind="research", task_profile="copy",
        )
        self.assertNotIn("--thinking", command)
        self.assertEqual(meta["model"], "gemini-flash")
        self.assertEqual(meta["effort"], "unsupported")
        self.assertEqual(meta["route_reason"], "non_reasoning")

    def test_agy_headless_effort_suffix_and_resume(self):
        command, meta = self.build(
            "agy", "agy_rw", "PROMPT", task_kind="code", task_profile="development",
        )
        dispatched, _ = dispatch.build_cli_command(
            "agy_rw", "PROMPT", "/fake/bin", team=self.team, _specs=self.specs,
            task_kind="code", task_profile="development",
        )
        self.assertEqual(command, dispatched)
        self.assertEqual(command[:6], ["/fake/bin", "--mode", "auto", "--sandbox", "--print", "PROMPT"])
        self.assertNotIn("--effort", command)
        self.assertTrue(meta["model"].endswith("-" + meta["effective_effort"]))
        self.assertEqual(command[-2:], ["--model", "gemini-2.5-flash-medium"])

        cid = "55555555-5555-4555-8555-555555555555"
        resumed, _ = self.build(
            "agy", "agy_rw", "PROMPT", task_kind="code", task_profile="development",
            session={"protocol": "agy", "resume_session_id": cid},
        )
        self.assertEqual(resumed[resumed.index("--conversation") + 1], cid)
        self.assertEqual(resumed[-2:], ["--conversation", cid])
        with self.assertRaises(ValueError):
            self.build(
                "agy", "agy_rw", "PROMPT", task_kind="code", task_profile="development",
                session={"protocol": "agy", "resume_session_id": "bad/id"},
            )

    def test_deepseek_headless_command_and_modes(self):
        adapter = get_adapter("deepseek")
        deepseek_team = json.loads(json.dumps(self.team))
        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "deepseek"}):
            command, meta = adapter.build_headless_command(
                "/fake/ds", "low", task_kind="code", team=deepseek_team,
            )
            dispatched, dispatched_meta = dispatch.build_deepseek_command(
                "/fake/ds", "low", task_kind="code", team=deepseek_team,
            )
            self.assertEqual(command, dispatched)
            self.assertEqual(meta, dispatched_meta)
            self.assertEqual(command, [
                "/fake/ds", "deepseek", "--profile", "headless",
                "--patch", str(config.DEEPSEEK_PATCH_DIR / "low.yml"),
                "--permission-mode", "read-only", "--json", "-",
            ])
            fallback, _ = adapter.build_deepseek_command("/fake/deepseek", "low", task_kind="code", team=deepseek_team)
            self.assertEqual(fallback[:2], ["/fake/deepseek", "--profile"])
            rw, rw_meta = adapter.build_deepseek_command(
                "/fake/deepseek", "high", task_kind="code", team=deepseek_team,
                permission_mode="workspace-write",
            )
            self.assertEqual(rw_meta["permission_mode"], "workspace-write")
            self.assertEqual(rw[rw.index("--permission-mode") + 1], "workspace-write")
            with self.assertRaisesRegex(ValueError, "权限模式"):
                adapter.build_deepseek_command("/fake/ds", "low", task_kind="code", team=deepseek_team,
                                          permission_mode="danger-full-access")
            with self.assertRaisesRegex(ValueError, "思考档"):
                adapter.build_deepseek_command("/fake/ds", "invalid", task_kind="code", team=deepseek_team)
            with tempfile.TemporaryDirectory() as other:
                with self.assertRaisesRegex(ValueError, "补丁"):
                    adapter.build_deepseek_command(
                        "/fake/ds", "low", task_kind="code", team=deepseek_team, patch_dir=Path(other),
                    )

    def test_deepseek_config_helpers_and_instruction(self):
        adapter = get_adapter("deepseek")
        self.assertEqual(adapter.channel_permission_mode("deepseek_ro", self.team), "read-only")
        self.assertEqual(adapter.channel_permission_mode("deepseek_rw", self.team), "workspace-write")
        with self.assertRaisesRegex(ValueError, "不支持的 DeepSeek 通道"):
            adapter.channel_permission_mode("deepseek_bad", self.team)
        bad_team = json.loads(json.dumps(self.team))
        bad_team["members"]["deepseek"]["cli"]["variants"]["deepseek_rw"] = ["--permission-mode", "read-only"]
        with self.assertRaisesRegex(ValueError, "权限模式配置"):
            adapter.channel_permission_mode("deepseek_rw", bad_team)
        bad_team["members"]["deepseek"]["cli"]["variants"]["deepseek_ro"] = ["--add-dir", "/tmp"]
        with self.assertRaisesRegex(ValueError, "不允许追加目录"):
            adapter.channel_permission_mode("deepseek_ro", bad_team)
        bad_team["members"]["deepseek"]["cli"]["variants"]["deepseek_ro"] = ["--permission-mode"]
        with self.assertRaisesRegex(ValueError, "缺少权限模式值"):
            adapter.channel_permission_mode("deepseek_ro", bad_team)

        self.assertEqual(adapter.write_task_kinds(self.team), frozenset({"code", "script"}))
        bad_team = json.loads(json.dumps(self.team))
        bad_team["members"]["deepseek"]["cli"]["write_task_kinds"] = []
        with self.assertRaisesRegex(ValueError, "非空字符串列表"):
            adapter.write_task_kinds(bad_team)
        bad_team["members"]["deepseek"]["cli"]["write_task_kinds"] = ["image"]
        with self.assertRaisesRegex(ValueError, "code 组"):
            adapter.write_task_kinds(bad_team)

        self.assertEqual(adapter.instruction("  plain task  "), "plain task")
        self.assertEqual(adapter.instruction(None), "")
        brief = self.root / "brief.md"
        brief.write_text("task", encoding="utf-8")
        self.assertIn(str(brief), adapter.instruction(str(brief)))

    def test_deepseek_final_text_and_rows(self):
        completed = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": " ok "})
        self.assertEqual(deepseek_mod.extract_deepseek_final_text(completed, 0), (True, "ok"))
        self.assertEqual(deepseek_mod.extract_deepseek_final_text(completed + "\n" + completed, 1)[0], False)
        failed = json.dumps({"type": "final", "reason": {"kind": "error", "error": {"code": "E1"}}})
        ok, text = deepseek_mod.extract_deepseek_final_text(failed, 0)
        self.assertFalse(ok)
        self.assertIn("E1", text)
        ok, text = deepseek_mod.extract_deepseek_final_text("not-json", 0)
        self.assertFalse(ok)
        self.assertIn("未返回结束事件", text)


class InteractiveCommandTests(AdapterTestBase):
    def test_interactive_command_builders_all_protocols(self):
        cwd = str(self.root)
        expectations = {
            "pi": ("--approve", "--provider gemini-app", "--model gemini-pro", "--thinking low"),
            "deepseek": ("--patch", "low.yml"),
            "claude": ("--model gpt-5", "--effort medium", "--session-id sid-3"),
            "codex": ("-s read-only", "-m gpt-5", 'model_reasoning_effort="high"'),
            "agy": ("--mode auto", "--model gemini-2.5-flash-low"),
        }
        metas = {
            "pi": {"model": "gemini-pro", "effective_effort": "low"},
            "deepseek": {"model": "deepseek-reasoner", "effective_effort": "low"},
            "claude": {"model": "gpt-5", "effective_effort": "medium"},
            "codex": {"model": "gpt-5", "effective_effort": "high"},
            "agy": {"member": "antigravity", "model": "gemini-2.5-flash-low", "effective_effort": "low"},
        }
        executables = {
            "pi": "/fake/pi", "deepseek": "/fake/ds", "claude": "/fake/claude",
            "codex": "/fake/codex", "agy": "/fake/agy",
        }
        session_ids = {p: f"sid-{i}" for i, p in enumerate(("pi", "deepseek", "claude", "codex", "agy"), 1)}
        for protocol, snippets in expectations.items():
            with self.subTest(protocol=protocol):
                built = get_adapter(protocol).build_interactive_command(
                    executable=executables[protocol], meta=metas[protocol], cwd=cwd,
                    session_id=session_ids[protocol],
                )
                self.assertTrue(built.startswith(f"cd -- {cwd} && exec "))
                for snippet in snippets:
                    self.assertIn(snippet, built)
                with patch.object(dispatch, "resolve_bin", return_value=executables[protocol]):
                    via_dispatch = dispatch._interactive_command(
                        protocol, executable=executables[protocol], meta=metas[protocol],
                        cwd=cwd, session_id=session_ids[protocol],
                    )
                self.assertEqual(built, via_dispatch)

    def test_resume_variants_and_pi_session_file(self):
        cwd = str(self.root)
        cid = "33333333-3333-4333-8333-333333333333"
        for protocol, executable, resume_flag in (
            ("codex", "/fake/codex", "resume"),
            ("claude", "/fake/claude", "--resume"),
            ("deepseek", "/fake/ds", "--resume"),
            ("agy", "/fake/agy", "--resume"),
        ):
            with self.subTest(protocol=protocol):
                cmd = get_adapter(protocol).build_interactive_command(
                    executable=executable, meta={"model": "m", "effective_effort": "low"},
                    cwd=cwd, session_id=cid, resume=True,
                )
                self.assertIn(f"{resume_flag} {cid}", cmd)
        deepseek_cmd = get_adapter("deepseek").build_interactive_command(
            executable="/fake/deepseek", meta={"model": "m", "effective_effort": "low"},
            cwd=cwd, session_id=cid,
        )
        self.assertIn("--profile deepseek-tui", deepseek_cmd)
        pi_file = self.root / "session.jsonl"
        pi_cmd = get_adapter("pi").build_interactive_command(
            executable="/fake/pi", meta={"model": "gemini-pro", "effective_effort": "low"},
            cwd=cwd, session_id=cid, resume=True, resume_file=pi_file,
        )
        self.assertIn(f"--session {pi_file}", pi_cmd)
        self.assertNotIn("--session-id", pi_cmd)
        with patch.object(dispatch, "resolve_bin", return_value="/fake/pi"):
            via_dispatch = dispatch._interactive_command(
                "pi", executable=None, meta={"model": "gemini-pro", "effective_effort": "low"},
                cwd=cwd, session_id=cid, resume=True, resume_file=pi_file,
            )
        self.assertEqual(pi_cmd, via_dispatch)

    def test_interactive_command_errors(self):
        with self.assertRaisesRegex(ValueError, "未找到 pi 可执行文件"):
            PiAdapter().build_interactive_command(
                executable=None, meta={}, cwd="/tmp", session_id="sid",
            )
        with self.assertRaisesRegex(ValueError, "不支持交互终端协议"):
            dispatch._interactive_command(
                "bogus", executable="/fake", meta={}, cwd="/tmp", session_id="sid",
            )
        with patch.object(dispatch, "resolve_bin", return_value=None), \
             patch.object(shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "未找到 pi 可执行文件"):
                dispatch._interactive_command(
                    "pi", executable=None, meta={}, cwd="/tmp", session_id="sid",
                )

    def test_codex_interactive_sandbox_lock_fail_closed_and_session_id_validation(self):
        adapter = CodexAdapter()
        sid = "11111111-1111-4111-8111-111111111111"
        # Fail-closed defaults to read-only for codex_ro, bare codex, empty/None meta, or mode=read-only
        for meta in (
            None,
            {},
            {"member": "codex_ro"},
            {"worker": "codex_ro", "mode": "read-only"},
            {"member": "codex"},
            {"mode": "read-only"},
        ):
            with self.subTest(meta=meta):
                cmd = adapter.build_interactive_command(
                    executable="/fake/codex", meta=meta, cwd="/tmp/proj",
                    session_id=sid, resume=True,
                )
                self.assertIn("-s read-only", cmd)
                self.assertNotIn("workspace-write", cmd)
                self.assertLess(cmd.index("-s read-only"), cmd.index(f"resume {sid}"))

        # codex_rw or bare mode=workspace-write unlocks workspace-write before resume
        for rw_meta in (
            {"member": "codex_rw", "model": "gpt-5", "effective_effort": "medium"},
            {"worker": "codex_rw", "mode": "workspace-write"},
            {"mode": "workspace-write"},
        ):
            with self.subTest(rw_meta=rw_meta):
                cmd = adapter.build_interactive_command(
                    executable="/fake/codex", meta=rw_meta, cwd="/tmp/proj",
                    session_id=sid, resume=True,
                )
                self.assertIn("-s workspace-write", cmd)
                self.assertLess(cmd.index("-s workspace-write"), cmd.index(f"resume {sid}"))

        # Member/mode conflicts MUST fail closed
        for bad_meta in (
            {"member": "codex_ro", "mode": "workspace-write"},
            {"worker": "codex_ro", "mode": "workspace-write"},
            {"member": "codex_rw", "mode": "read-only"},
            {"worker": "codex_rw", "mode": "read-only"},
        ):
            with self.subTest(bad_meta=bad_meta), self.assertRaisesRegex(
                ValueError, "Codex 交互接管成员与读写模式冲突"
            ):
                adapter.build_interactive_command(
                    executable="/fake/codex", meta=bad_meta, cwd="/tmp/proj",
                    session_id=sid, resume=True,
                )

        # Direct build_interactive_command(..., resume=True) validates session_id across Codex/AGY/DeepSeek
        for proto in ("codex", "agy", "deepseek"):
            proto_adapter = get_adapter(proto)
            for bad_sid in ("", "   ", "../escape", "-flag", "sid with space", "bad\nid"):
                with self.subTest(proto=proto, bad_sid=bad_sid), self.assertRaisesRegex(
                    ValueError, "无效会话 ID"
                ):
                    proto_adapter.build_interactive_command(
                        executable=f"/fake/{proto}",
                        meta={"member": f"{proto}_ro"} if proto != "deepseek" else {},
                        cwd="/tmp/proj",
                        session_id=bad_sid,
                        resume=True,
                    )

    def test_codex_session_parts_three_round_idempotent_resume(self):
        adapter = CodexAdapter()
        spec = self.specs["codex_ro"]
        sid = "11111111-1111-4111-8111-111111111111"
        session = {
            "protocol": "codex",
            "output_file": "/tmp/codex-out.txt",
            "resume_session_id": sid,
        }
        base_args = list(spec["base_args"])
        expected_base = ["exec", "resume", "--skip-git-repo-check"]
        expected_extra = ["-c", 'sandbox_mode="read-only"']
        expected_session_flags = ["--json", "-o", "/tmp/codex-out.txt", sid]
        for round_idx in range(1, 4):
            base_args, extra_flags, session_flags = adapter.session_parts(
                session=session, spec=spec, base_args=base_args, sessions=dispatch.sessions,
            )
            self.assertEqual(base_args, expected_base, f"round={round_idx}")
            self.assertEqual(base_args.count("resume"), 1, f"round={round_idx}")
            self.assertEqual(extra_flags, expected_extra, f"round={round_idx}")
            self.assertEqual(session_flags, expected_session_flags, f"round={round_idx}")


class UsageAndParsingTests(AdapterTestBase):
    def test_codex_progress_and_transport_summary(self):
        self.assertEqual(codex_mod.codex_progress("", "p"), "stderr 为空")
        stderr = "OpenAI Codex v1\nhook: SessionStart\ncodex\n"
        self.assertIn("CLI 已启动", codex_mod.codex_progress(stderr, "p"))
        self.assertIn("已出现模型回复标记", codex_mod.codex_progress(stderr, "p"))
        self.assertEqual(codex_mod.transport_summary(""), "未捕获可识别的 transport 字段")
        summary = codex_mod.transport_summary("GET https://api.example.com/v1/secret?key=1 HTTP/1.1 500\n")
        self.assertIn("https://api.example.com/v1/*", summary)
        self.assertIn("HTTP 500", summary)
        self.assertNotIn("secret", summary)
        self.assertNotIn("key=1", summary)

    def test_pi_recovery_helpers(self):
        self.assertEqual(pi_mod.pi_recovery_code("Native response failed verification: [NATIVE_CONNECTION_FAILED]"),
                         "NATIVE_CONNECTION_FAILED")
        self.assertEqual(pi_mod.pi_recovery_code("unknown"), None)
        self.assertEqual(pi_mod.pi_recovery_code(None), None)
        self.assertEqual(pi_mod.pi_recovery_prompt("UNSUPPORTED_NATIVE_TOOL_REPORT"),
                         pi_mod.PI_NATIVE_TOOL_CONTINUE_PROMPT)
        self.assertEqual(pi_mod.pi_recovery_prompt("NATIVE_CONNECTION_FAILED"),
                         pi_mod.PI_CONTINUE_PROMPT)
        self.assertEqual(dispatch._PI_CONTINUE_PROMPT, pi_mod.PI_CONTINUE_PROMPT)
        self.assertEqual(dispatch._PI_NATIVE_TOOL_CONTINUE_PROMPT, pi_mod.PI_NATIVE_TOOL_CONTINUE_PROMPT)

    def test_pi_message_helpers_and_session_file_errors(self):
        path = self.root / "pi.jsonl"
        lines = [
            json.dumps({"type": "session", "id": "sid"}),
            json.dumps({"type": "message", "message": {"role": "user", "content": "hi"}}),
            "{broken",
            json.dumps({"type": "message", "message": {
                "role": "assistant",
                "content": [{"type": "toolCall", "name": "read"}, {"type": "text", "text": "done"}],
            }}),
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        messages = pi_mod.pi_session_messages(path)
        self.assertEqual(len(messages), 2)
        self.assertEqual(pi_mod.pi_message_text(messages[0]), "hi")
        self.assertEqual(pi_mod.pi_message_text(messages[1]), "done")
        self.assertEqual(pi_mod.pi_message_text({"content": [{"type": "image"}]}), "")
        self.assertTrue(pi_mod.pi_message_has_tool_call(messages[1]))
        self.assertFalse(pi_mod.pi_message_has_tool_call(messages[0]))
        self.assertEqual(pi_mod.pi_session_messages(self.root / "missing.jsonl"), [])

        cid = "33333333-3333-4333-8333-333333333331"
        home = self.root / "home"
        folder = home / ".pi" / "agent" / "sessions" / "--test--"
        folder.mkdir(parents=True)
        sfile = folder / f"2026-12-22_{cid}.jsonl"
        sfile.write_text(
            json.dumps({"type": "session", "id": cid, "cwd": str(self.root)}) + "\n",
            encoding="utf-8",
        )
        with patch.object(Path, "home", return_value=home):
            adapter = PiAdapter()
            self.assertEqual(adapter.find_session_file(cid), sfile.resolve())
            self.assertEqual(adapter.find_resume_file(cid, {}, str(self.root)), sfile.resolve())
            with self.assertRaisesRegex(ValueError, "cwd 不匹配"):
                adapter.find_resume_file(cid, {}, str(self.root / "other"))
            with self.assertRaisesRegex(ValueError, "找不到 Pi 会话文件"):
                adapter.find_resume_file("44444444-4444-4444-8444-444444444441", {}, str(self.root))
            sfile.write_text(json.dumps({"type": "session", "id": "wrong"}) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "session_id 不匹配"):
                adapter.find_resume_file(cid, {}, str(self.root))
            second = home / ".pi" / "agent" / "sessions" / "--other--" / f"2026-12-22_{cid}.jsonl"
            second.parent.mkdir(parents=True)
            second.write_text(json.dumps({"type": "session", "id": cid, "cwd": str(self.root)}) + "\n",
                              encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "找到多个 Pi 会话文件"):
                adapter.find_session_file(cid)

    def test_agy_resume_file_and_reply_extraction(self):
        cid = "55555555-5555-4555-8555-555555555555"
        home = self.root / "home"
        db = home / ".gemini" / "antigravity" / "conversations" / f"{cid}.db"
        db.parent.mkdir(parents=True)
        header = b"SQLite format 3\x00" + b"\x00" * (100 - len(b"SQLite format 3\x00"))
        db.write_bytes(header)
        with patch.object(Path, "home", return_value=home):
            adapter = AgyAdapter()
            self.assertEqual(adapter.find_session_file(cid), db.resolve())
            self.assertEqual(adapter.find_resume_file(cid), db.resolve())
            self.assertEqual(dispatch._agy_resume_file(cid), db.resolve())
            with self.assertRaisesRegex(ValueError, "找不到 agy 会话 DB"):
                adapter.find_resume_file("66666666-6666-4666-8666-666666666666")
            with self.assertRaises(ValueError):
                adapter.find_session_file("../" + db.stem)
            db.write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "文件头无效"):
                adapter.find_resume_file(cid)
            db.write_bytes(header)
            with patch.object(Path, "open", side_effect=PermissionError):
                with self.assertRaisesRegex(ValueError, "文件头不可读"):
                    dispatch._agy_resume_file(cid)
            sidecar = db.with_suffix(".db-wal")
            sidecar.write_bytes(b"x")
            db.unlink()
            outside = self.root / "outside.db"
            outside.write_bytes(header)
            db.symlink_to(outside)
            self.assertIsNone(adapter.find_session_file(cid))

    def test_adapter_headless_output_parsers(self):
        codex_out = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "codex-s1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "codex"}}),
        ])
        codex_parsed = get_adapter("codex").parse_headless_output(
            codex_out, sessions=dispatch.sessions,
        )
        self.assertEqual(codex_parsed["session_id"], "codex-s1")
        self.assertEqual(codex_parsed["text"], "codex")

        claude_parsed = get_adapter("claude").parse_headless_output(
            json.dumps({"type": "result", "result": "claude", "session_id": "claude-s1",
                        "usage": {"input_tokens": 5, "output_tokens": 2}}),
            sessions=dispatch.sessions,
        )
        self.assertEqual(claude_parsed["session_id"], "claude-s1")
        self.assertEqual(claude_parsed["text"], "claude")
        self.assertEqual(claude_parsed["usage"], {"input_tokens": 5, "output_tokens": 2})

        pi_out = "\n".join([
            json.dumps({"type": "session", "id": "pi-s1"}),
            json.dumps({"type": "message_end", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "pi"}],
                "usage": {"input": 4, "output": 1, "cacheRead": 0},
            }}),
        ])
        pi_parsed = get_adapter("pi").parse_headless_output(pi_out, sessions=dispatch.sessions)
        self.assertEqual(pi_parsed["session_id"], "pi-s1")
        self.assertEqual(pi_parsed["text"], "pi")
        self.assertEqual(pi_parsed["usage"]["input_tokens"], 4)
        self.assertEqual(pi_parsed["usage"]["output_tokens"], 1)

        agy_parsed = get_adapter("agy").parse_headless_output(
            json.dumps({"conversation_id": "agy-s1", "response": "agy",
                        "usage": {"input_tokens": 3, "output_tokens": 1}}),
            sessions=dispatch.sessions,
        )
        self.assertEqual(agy_parsed["session_id"], "agy-s1")
        self.assertEqual(agy_parsed["text"], "agy")
        self.assertEqual(agy_parsed["usage"]["input_tokens"], 3)

    def test_session_file_discovery_for_native_protocols(self):
        home = self.root / "home"
        home.mkdir()
        codex_sid = "codex-session-1"
        claude_sid = "22222222-2222-4222-8222-222222222222"
        deepseek_sid = "deepseek-session-1"
        codex_file = home / ".codex" / "sessions" / "2026" / f"rollout-{codex_sid}.jsonl"
        claude_file = home / ".claude" / "projects" / "--test--" / f"{claude_sid}.jsonl"
        deepseek_file = home / ".deepseek" / "sessions" / "--test--" / deepseek_sid / "session.v4.jsonl.zstd"
        for path in (codex_file, claude_file, deepseek_file):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(CodexAdapter().find_session_file(codex_sid), codex_file.resolve())
            self.assertEqual(ClaudeAdapter().find_session_file(claude_sid), claude_file.resolve())
            self.assertEqual(DeepSeekAdapter().find_session_file(deepseek_sid), deepseek_file.resolve())
            self.assertEqual(dispatch._find_task_session_file("codex", codex_sid), codex_file.resolve())
            self.assertEqual(dispatch._find_task_session_file("claude", claude_sid), claude_file.resolve())
            self.assertEqual(dispatch._find_task_session_file("deepseek", deepseek_sid), deepseek_file.resolve())
            self.assertIsNone(dispatch._find_task_session_file("unknown", "sid-unknown"))
            with self.assertRaises(ValueError):
                dispatch._find_task_session_file("codex", "../bad")
            entry = {"session_file": str(codex_file)}
            self.assertEqual(CodexAdapter().find_session_file(codex_sid, entry), codex_file.resolve())

    def test_session_discovery_forwards_sessions_module(self):
        fake_sessions = Mock()
        home = self.root / "home-sessions"
        home.mkdir()
        codex_sid = "codex-session-forward"
        with patch.object(Path, "home", return_value=home):
            CodexAdapter().find_session_file(codex_sid, sessions=fake_sessions)
            ClaudeAdapter().find_resume_file(codex_sid, sessions=fake_sessions)
        self.assertTrue(any(
            call.args == (codex_sid,) for call in fake_sessions.validate_session_id.call_args_list
        ))
        fake_dispatch_sessions = Mock()
        with patch.object(dispatch, "sessions", fake_dispatch_sessions):
            dispatch._find_task_session_file("codex", codex_sid)
        self.assertTrue(any(
            call.args == (codex_sid,)
            for call in fake_dispatch_sessions.validate_session_id.call_args_list
        ))


class DispatchCompatibilityTests(AdapterTestBase):
    def test_dispatch_helpers_delegate_to_adapters(self):
        path = self.root / "rows.jsonl"
        path.write_text('{"type":"x"}\nnot-json\n', encoding="utf-8")
        self.assertEqual(dispatch._jsonl_rows(path), base_mod.jsonl_rows(path))
        self.assertEqual(dispatch._content_text([{"type": "text", "text": " a "}]), "a")
        self.assertEqual(dispatch._squash_text(" a  b\n"), "a b")
        self.assertTrue(dispatch._prompt_matches("prefix a  b suffix", "a b"))
        self.assertFalse(dispatch._prompt_matches("prefix", ""))
        final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "ok"})
        self.assertEqual(dispatch._extract_deepseek_final_text(final, 0), (True, "ok"))
        self.assertEqual(dispatch._deepseek_instruction(" task "), "task")
        self.assertEqual(dispatch._pi_recovery_code("NATIVE_CONNECTION_FAILED"), "NATIVE_CONNECTION_FAILED")
        self.assertEqual(dispatch._pi_recovery_prompt("UNSUPPORTED_NATIVE_TOOL_REPORT"),
                         pi_mod.PI_NATIVE_TOOL_CONTINUE_PROMPT)
        self.assertEqual(dispatch._pi_message_text({"content": " hi "}), "hi")
        self.assertFalse(dispatch._pi_message_has_tool_call({"content": "hi"}))
        self.assertEqual(dispatch._deepseek_spec(self.team), deepseek_mod.deepseek_spec(self.team))
        self.assertEqual(dispatch._deepseek_headless_command("/fake/ds", {
            "effective_effort": "low", "permission_mode": "read-only",
        }), deepseek_mod.deepseek_headless_command("/fake/ds", {
            "effective_effort": "low", "permission_mode": "read-only",
        }))
        props = dispatch._cli_specs(self.team)
        self.assertEqual(props, self.specs)

    def test_dispatch_monkeypatch_anchors_flow_through_adapters(self):
        # build_cli_command must keep using dispatch.load_team (one call when specs absent).
        team = self.team
        with patch.object(dispatch, "load_team", return_value=team) as load:
            command, _ = dispatch.build_cli_command(
                "claude", "prompt", "/fake/bin", task_kind="code", task_profile="development",
            )
        self.assertEqual(load.call_count, 1)
        self.assertIn("--model", command)
        # _interactive_command resolves pi via dispatch.resolve_bin.
        with patch.object(dispatch, "resolve_bin", return_value="/patched/pi"):
            cmd = dispatch._interactive_command(
                "pi", executable=None, meta={"model": "gemini-pro", "effective_effort": "low"},
                cwd="/tmp", session_id="sid-1",
            )
        self.assertIn("/patched/pi --approve", cmd)
        # build_deepseek_command uses dispatch.load_team when team omitted.
        deepseek_team = json.loads(json.dumps(team))
        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "deepseek"}), \
             patch.object(dispatch, "load_team", return_value=deepseek_team) as load:
            deepseek_cmd, _ = dispatch.build_deepseek_command("/fake/ds", "low", task_kind="code")
        self.assertEqual(load.call_count, 1)
        self.assertIn("--permission-mode", deepseek_cmd)


if __name__ == "__main__":
    unittest.main()
