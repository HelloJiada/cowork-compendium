"""Targeted tests for explicit DeepSeek read-only/write channels and gating."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import typing
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config, dispatch, reviews, sessions
from tests._helpers import patch_unpaused_team


def _final(text: str = "OK") -> str:
    return json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": text})


class DshModeConfigAndCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        patch_unpaused_team(self)

    def test_config_declares_explicit_modes_and_write_scope(self) -> None:
        team = config.load_team()
        cli = team["members"]["deepseek"]["cli"]
        self.assertEqual(cli["variants"]["deepseek_ro"], ["--permission-mode", "read-only"])
        self.assertEqual(cli["variants"]["deepseek_rw"], ["--permission-mode", "workspace-write"])
        self.assertEqual(cli["write_task_kinds"], ["code", "script"])
        self.assertEqual(config.resolve_member_id("deepseek_ro"), "deepseek")
        self.assertEqual(config.resolve_member_id("deepseek_rw"), "deepseek")
        self.assertIn("read-only", team["members"]["deepseek"]["channel"])
        self.assertIn("workspace-write", team["members"]["deepseek"]["channel"])

    def test_build_command_defaults_read_only_and_never_adds_directory(self) -> None:
        default_cmd, default_meta = dispatch.build_deepseek_command("/fake/ds", task_kind="code", task_profile="development")
        self.assertEqual(default_cmd[default_cmd.index("--permission-mode") + 1], "read-only")
        self.assertEqual(default_meta["permission_mode"], "read-only")
        self.assertNotIn("--add-dir", default_cmd)

        rw_cmd, rw_meta = dispatch.build_deepseek_command(
            "/fake/deepseek", task_kind="script", task_profile="script", permission_mode="workspace-write"
        )
        self.assertEqual(rw_cmd[rw_cmd.index("--permission-mode") + 1], "workspace-write")
        self.assertEqual(rw_meta["permission_mode"], "workspace-write")
        self.assertNotIn("--add-dir", rw_cmd)
        for arg in rw_cmd:
            self.assertFalse(arg.startswith("--add-dir="))

        with self.assertRaises(ValueError):
            dispatch.build_deepseek_command("/fake/deepseek", permission_mode="danger-full-access")


class DshHeadlessSessionTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.cwd = str(Path(workspace.name).resolve())
        mocks = (
            patch.object(dispatch, "resolve_bin", return_value="/fake/ds"),
            patch.object(dispatch.subprocess, "run"),
            patch.object(Path, "home", return_value=Path(self.cwd)),
        )
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)
        self.run = dispatch.subprocess.run

    @staticmethod
    def _result(sid, *, completed=True):
        return subprocess.CompletedProcess([], 0 if completed else 1, "\n".join(map(json.dumps, [
            {"type": "session", "sessionId": sid},
            {"type": "status", "phase": "step_end", "usage": {"inputTokens": 13, "outputTokens": 2}},
            {"type": "final", "sessionId": sid, "reason": {"kind": "completed" if completed else "error"}, "text": "OK"},
        ])), "")

    def _dispatch(self, worker="deepseek_ro", **kwargs):
        options = dict(cwd=self.cwd, task_id="headless", task_kind="research", task_profile="research", terminal=False, **kwargs)
        if worker == "deepseek":
            return dispatch.dispatch_deepseek("检查", **options)
        if worker == "deepseek_rw":
            options.update(task_kind="code", task_profile="development", reviewer="xiaolongbao")
        return dispatch.dispatch_cli(worker, "检查", **options)

    def test_both_entry_points_and_permissions_resume_then_replace_across_mains(self):
        for worker, mode in (("deepseek_ro", "read-only"), ("deepseek_rw", "workspace-write"), ("deepseek", "read-only")):
            with self.subTest(worker=worker):
                old = f"session-{worker}-old"
                new = f"session-{worker}-new"
                session_file = Path(self.cwd) / ".deepseek/sessions/project" / old / "session.v4.jsonl.zstd"
                session_file.parent.mkdir(parents=True)
                session_file.touch()
                self.run.side_effect = [self._result(old), self._result(old), self._result(new)]
                sessions.set_active_main(("codex", "main-one"))
                self.assertEqual(self._dispatch(worker, allow_cache=True), "OK")
                self.assertNotIn("--session-id", self.run.call_args.args[0])
                record = sessions.get_task_session("headless", worker=worker)
                self.assertEqual(record["session_id"], old)
                self.assertEqual(record["session_file"], str(session_file))
                self.assertEqual((record["protocol"], record["worker_member"], record["mode"]), ("deepseek", "deepseek", mode))
                self.assertEqual(record["model"], "deepseek-reasoner")
                self.assertIn(record["effort"], ("low", "high"))
                self.assertEqual(record["last_usage"], {"inputTokens": 13, "outputTokens": 2})
                self.assertIsNone(record["context_tokens"])
                sessions.set_active_main(("claude", "main-two"))
                self.assertEqual(self._dispatch(worker, allow_cache=True), "OK")
                cmd = self.run.call_args.args[0]
                start = cmd.index("--session-id")
                self.assertEqual(cmd[start:start + 2], ["--session-id", old])
                self.assertLess(cmd.index("--profile"), start)
                self.assertEqual(cmd[-2:], ["--json", "-"])
                self.assertEqual(self._dispatch(worker, fresh_session=True, allow_cache=True), "OK")
                self.assertNotIn("--session-id", self.run.call_args.args[0])
                self.assertEqual(sessions.get_task_session("headless", worker=worker)["session_id"], new)

    def test_scope_mismatch_blocks_before_deepseek_launch(self):
        base = dict(member="deepseek_ro", worker_member="deepseek", protocol="deepseek", mode="read-only",
                    cwd=self.cwd, session_id="session-old", model="deepseek-reasoner", effort="low")
        subdir = Path(self.cwd) / "subdir"
        subdir.mkdir()
        for field, value, reason in (
            ("mode", "workspace-write", "mode/project_root"),
            ("cwd", str(Path(self.cwd).parent), "mode/project_root"),
            ("cwd", str(subdir), "cwd"),
            ("effort", "high", "effort"),
        ):
            with self.subTest(field=field, value=value):
                sessions.delete_task_session("headless")
                cwd = Path(self.cwd)
                (cwd / ".git").mkdir(exist_ok=True)
                sessions.record_task_session("headless", **(base | {field: value}))
                self.assertIn(reason + " 不匹配", self._dispatch())
        self.run.assert_not_called()

    def test_unknown_id_fails_without_cold_start(self):
        self.run.side_effect = [
            self._result("session-old"),
            subprocess.CompletedProcess([], 1, "", 'session "session-old" does not exist; omit --session-id to start a new Session'),
        ]
        self.assertEqual(self._dispatch("deepseek"), "OK")
        result = self._dispatch("deepseek")
        self.assertIn("does not exist", result)
        self.assertIn("fresh_session=True", result)
        record = sessions.get_task_session("headless", worker="deepseek")
        self.assertEqual((record["session_id"], record["status"]), ("session-old", "invalid"))
        self.assertIn("会话已失效", self._dispatch("deepseek"))
        self.assertEqual(self.run.call_count, 2)

    def test_error_and_timeout_preserve_verified_ids(self):
        for outcome, process in (
            ("error", self._result("session-error", completed=False)),
            ("timeout", subprocess.TimeoutExpired("deepseek", 2, output=b'{"type":"session","sessionId":"session-timeout"}\n')),
        ):
            with self.subTest(outcome=outcome):
                self.run.side_effect = [process]
                self.assertTrue(self._dispatch(fresh_session=True).startswith("[ERROR]"))
                record = sessions.get_task_session("headless", worker="deepseek_ro")
                self.assertEqual((record["session_id"], record["status"]), (f"session-{outcome}", outcome))

    def test_unverified_id_rejected_instead_of_recorded(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, _final(), "")
        self.assertIn("未返回可核验的 sessionId", self._dispatch())
        self.assertIsNone(sessions.get_task_session("headless"))
        self.run.side_effect = [self._result("session-old"), self._result("session-other")]
        self.assertEqual(self._dispatch(), "OK")
        self.assertIn("sessionId 不一致", self._dispatch())
        self.assertEqual(sessions.get_task_session("headless")["session_id"], "session-old")


class DshSyncModeTests(unittest.TestCase):
    def setUp(self) -> None:
        patch_unpaused_team(self, headless=True)
        env_patch = patch.dict(os.environ, {"COWORK_ACTIVE_PM": "claude"})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _dispatch(self, member: str, prompt: str, **kwargs):
        with patch.object(dispatch.quota, "check_available") as quota_check, \
             patch.object(dispatch, "resolve_bin", return_value="/fake/ds") as resolve, \
             patch.object(dispatch.subprocess, "run", return_value=Mock(
                 returncode=0, stdout=_final(), stderr=""
             )) as run:
            result = dispatch.dispatch_cli(member, prompt, task_profile="development", terminal=False, **kwargs)
        return result, quota_check, resolve, run

    def test_existing_dispatch_deepseek_remains_read_only_without_escalation(self) -> None:
        for kind, author in (("code", "codex"), ("research", None), ("doc_review", "codex")):
            with self.subTest(kind=kind), \
                 patch.object(dispatch.quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/ds"), \
                 patch.object(dispatch.subprocess, "run", return_value=Mock(
                     returncode=0, stdout=_final(), stderr=""
                 )) as run:
                self.assertEqual(
                    dispatch.dispatch_deepseek("review task", author=author, task_kind=kind, task_profile="research", terminal=False), "OK"
                )
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "read-only")
                self.assertNotIn("--add-dir", cmd)
                self.assertNotIn("workspace-write", cmd)
        self.assertNotIn("permission_mode", inspect.signature(dispatch.dispatch_deepseek).parameters)

    def test_deepseek_ro_sync_channel_is_read_only(self) -> None:
        result, quota_check, resolve, run = self._dispatch(
            "deepseek_ro", "review", task_kind="doc_review"
        )
        self.assertEqual(result, "OK")
        quota_check.assert_called_once()
        self.assertEqual(quota_check.call_args.args[0], "deepseek")
        resolve.assert_called_once()
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "read-only")
        self.assertNotIn("--add-dir", cmd)
        self.assertIn("review", run.call_args.kwargs["input"])

    def test_deepseek_rw_sync_channel_allows_code_and_script_with_gates(self) -> None:
        for kind in ("code", "script"):
            with self.subTest(kind=kind):
                result, quota_check, _resolve, run = self._dispatch(
                    "deepseek_rw", "implement slice", task_kind=kind, reviewer="codex"
                )
                self.assertEqual(result, "OK")
                self.assertEqual(quota_check.call_args.args[0], "deepseek")
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "workspace-write")
                self.assertNotIn("--add-dir", cmd)
                self.assertTrue(all(not arg.startswith("--add-dir=") for arg in cmd))
                self.assertIn("implement slice", run.call_args.kwargs["input"])

    def test_deepseek_rw_rejects_non_implementation_task_kinds_before_spawn(self) -> None:
        for kind in (
            "research", "planning", "writing", "doc_review", "second_opinion",
            "image", "video", "deterministic",
        ):
            with self.subTest(kind=kind), \
                 patch.object(dispatch.quota, "check_available") as quota_check, \
                 patch.object(dispatch, "resolve_bin") as resolve, \
                 patch.object(dispatch.subprocess, "run") as run:
                result = dispatch.dispatch_cli(
                    "deepseek_rw", "task", task_kind=kind, task_profile="research", reviewer="codex"
                )
                self.assertIn("[ERROR]", result)
                self.assertIn("workspace-write", result)
                quota_check.assert_not_called()
                resolve.assert_not_called()
                run.assert_not_called()

    def test_deepseek_rw_requires_identity_reviewer_and_rejects_scope_expansion(self) -> None:
        cases = (
            ({"task_kind": "code"}, "reviewer"),
            ({"task_kind": "code", "reviewer": "deepseek"}, "differ"),
            ({"task_kind": "code", "reviewer": "deepseek_ro"}, "differ"),
            ({"task_kind": "code", "reviewer": "codex", "model": "deepseek-chat"}, "model"),
            ({"task_kind": "code", "reviewer": "codex", "add_dirs": ["/tmp"]}, "add_dirs"),
            ({"task_kind": "code", "reviewer": "codex", "allowed_tools": ["Write"]}, "allowed_tools"),
        )
        for kwargs, needle in cases:
            with self.subTest(kwargs=kwargs), \
                 patch.object(dispatch.quota, "check_available") as quota_check, \
                 patch.object(dispatch, "resolve_bin") as resolve, \
                 patch.object(dispatch.subprocess, "run") as run:
                result = dispatch.dispatch_cli("deepseek_rw", "task", task_profile="development", **kwargs)
                self.assertIn("[ERROR]", result)
                self.assertIn(needle, result)
                quota_check.assert_not_called()
                resolve.assert_not_called()
                run.assert_not_called()

    def test_deepseek_rw_pm_and_quota_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "auth.md"
            evidence.write_text("authorized", encoding="utf-8")
            with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "deepseek"}):
                with patch.object(dispatch.quota, "check_available") as quota_check, \
                     patch.object(dispatch, "resolve_bin") as resolve, \
                     patch.object(dispatch.subprocess, "run") as run:
                    result = dispatch.dispatch_cli(
                        "deepseek_rw", "task", task_kind="code", reviewer="codex"
                    )
                    self.assertIn("PM author", result)
                    quota_check.assert_not_called()
                    resolve.assert_not_called()
                    run.assert_not_called()
                with patch.object(dispatch.quota, "check_available") as quota_check, \
                     patch.object(dispatch, "resolve_bin") as resolve, \
                     patch.object(dispatch.subprocess, "run") as run:
                    result = dispatch.dispatch_cli(
                        "deepseek_rw", "task", task_kind="code", task_profile="development", reviewer="codex",
                        fallback_reason="quota_exhausted", fallback_evidence=str(evidence),
                    )
                    self.assertIn("PM self-CLI dispatch is blocked", result)
                    quota_check.assert_not_called()
                    resolve.assert_not_called()
                    run.assert_not_called()

        with patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch, "resolve_bin") as resolve, \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_cli(
                "deepseek_rw", "task", task_kind="code", task_profile="development", reviewer="codex"
            )
            self.assertIn("冷却拦截", result)
            resolve.assert_not_called()
            run.assert_not_called()


class DshAsyncModeTests(unittest.TestCase):
    def setUp(self) -> None:
        patch_unpaused_team(self)
        env_patch = patch.dict(os.environ, {"COWORK_ACTIVE_PM": "claude"})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_start_job_explicit_deepseek_channels_use_deepseek_quota_and_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(reviews, "STATE_DIR", Path(tmp)), \
             patch.object(reviews.quota, "check_available") as quota_check, \
             patch.object(reviews, "_ps", return_value="start"), \
             patch.object(reviews.subprocess, "Popen", return_value=Mock(pid=4321)) as popen:
            started_rw = reviews.start_job(
                "cli", member="deepseek_rw", prompt="implement", task_kind="code", task_profile="development",
                reviewer="codex", timeout_sec=60,
            )
            started_ro = reviews.start_job(
                "cli", member="deepseek_ro", prompt="review", task_kind="doc_review", task_profile="doc_review",
                timeout_sec=60,
            )
        self.assertIn("job_id", started_rw)
        self.assertIn("job_id", started_ro)
        self.assertEqual([call.args[0] for call in quota_check.call_args_list], ["deepseek", "deepseek"])
        self.assertEqual(popen.call_count, 2)

        payload_rw = {"kind": "cli", "request": {
            "member": "deepseek_rw", "prompt": "implement", "task_kind": "code",
            "reviewer": "codex", "timeout_sec": 60, "max_return_chars": 0,
        }}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(reviews, "STATE_DIR", Path(tmp)), \
             patch.object(sys, "stdin", io.StringIO(json.dumps(payload_rw))), \
             patch.object(reviews, "dispatch_cli", return_value="written") as dispatch_cli:
            with reviews.database() as db:
                db.execute("INSERT INTO reviews (id, status) VALUES ('job', 'running')")
            reviews.run("job")
            result = reviews.read("job")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"], "written")
        self.assertEqual(dispatch_cli.call_args.args[0], "deepseek_rw")

    def test_start_job_rejects_deepseek_escalation_and_invalid_routes_before_spawn(self) -> None:
        cases = (
            (("cli",), {"member": "deepseek_rw", "prompt": "x", "task_kind": "research", "reviewer": "codex"}, "workspace-write"),
            (("cli",), {"member": "deepseek_rw", "prompt": "x", "task_kind": "code"}, "reviewer"),
            (("cli",), {"member": "deepseek_rw", "prompt": "x", "task_kind": "code", "reviewer": "codex", "add_dirs": ["/tmp"]}, "add_dirs"),
            (("cli",), {"member": "deepseek_rw", "prompt": "x", "task_kind": "code", "reviewer": "codex", "permission_mode": "workspace-write"}, "不支持参数"),
            (("deepseek",), {"task": "x", "task_kind": "code", "author": "codex", "permission_mode": "workspace-write"}, "不支持参数"),
        )
        for kind_args, request, needle in cases:
            with self.subTest(kind=kind_args[0], request=request), \
                 tempfile.TemporaryDirectory() as tmp, \
                 patch.object(reviews, "STATE_DIR", Path(tmp)), \
                 patch.object(reviews.quota, "check_available"), \
                 patch.object(reviews.subprocess, "Popen") as popen:
                result = reviews.start_job(*kind_args, task_profile="development", **request)
                self.assertIn("error", result)
                self.assertIn(needle, result["error"])
                popen.assert_not_called()

    def test_mcp_literals_docstrings_and_forwarding(self) -> None:
        try:
            from cowork import mcp_server
        except ImportError:
            self.skipTest("MCP package unavailable")
        for name in ("dispatch_cli", "start_cli_job"):
            annotation = typing.get_type_hints(getattr(mcp_server, name))["member"]
            self.assertIn("deepseek_ro", typing.get_args(annotation))
            self.assertIn("deepseek_rw", typing.get_args(annotation))
            doc = getattr(mcp_server, name).__doc__ or ""
            self.assertIn("deepseek_ro", doc)
            self.assertIn("deepseek_rw", doc)
            self.assertIn("workspace-write", doc)
        for name in ("dispatch_deepseek", "start_deepseek_job"):
            doc = getattr(mcp_server, name).__doc__ or ""
            self.assertIn("read-only", doc)
            self.assertIn("deepseek_rw", doc)
            self.assertIn("不追加目录", doc)

        async def forward() -> None:
            with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as call:
                self.assertEqual(
                    await mcp_server.dispatch_cli(
                        "deepseek_rw", "task", task_kind="code", reviewer="codex"
                    ),
                    "ok",
                )
            self.assertEqual(call.call_args.args[0], "deepseek_rw")
            with patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j1"}) as start:
                self.assertEqual(
                    await mcp_server.start_cli_job(
                        "deepseek_ro", "task", task_kind="doc_review"
                    ),
                    {"job_id": "j1"},
                )
            self.assertEqual(start.call_args.args[0], "cli")
            self.assertEqual(start.call_args.kwargs["member"], "deepseek_ro")

        asyncio.run(forward())


if __name__ == "__main__":
    unittest.main()
