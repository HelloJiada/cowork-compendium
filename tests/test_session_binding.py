"""Tests for persistent worker CLI session binding (Codex / Claude native resume)."""

from __future__ import annotations

import json
import sqlite3
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, config, dispatch, reviews, sessions
from tests._helpers import patch_unpaused_team


class SessionIdentityTests(unittest.TestCase):
    def test_identity_validation_and_scoping(self):
        self.assertIsNone(sessions.normalize_main_identity(None, None))
        for pair in (("deepseek", None), (None, "sid"), ("deepseek", " "), ("bad cli", "sid")):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                sessions.normalize_main_identity(*pair)
        self.assertEqual(sessions.normalize_main_identity(" DeepSeek ", " main-1 "), ("deepseek", "main-1"))

        with tempfile.TemporaryDirectory() as tmp:
            project_a = Path(tmp) / "a"
            project_b = Path(tmp) / "b"
            project_a.mkdir()
            project_b.mkdir()
            specs = dispatch._cli_specs()
            key_a, scope_a = sessions.binding_scope(("deepseek", "main-1"), "codex_ro", specs["codex_ro"], str(project_a))
            key_b, _ = sessions.binding_scope(("deepseek", "main-2"), "codex_ro", specs["codex_ro"], str(project_a))
            key_c, _ = sessions.binding_scope(("deepseek", "main-1"), "codex_ro", specs["codex_ro"], str(project_b))
            key_d, _ = sessions.binding_scope(("deepseek", "main-1"), "codex_rw", specs["codex_rw"], str(project_a))
            self.assertNotEqual(key_a, key_b)
            self.assertNotEqual(key_a, key_c)
            self.assertNotEqual(key_a, key_d)
            self.assertEqual(scope_a["worker"], "codex_ro")
            self.assertEqual(scope_a["mode"], "read-only")
            self.assertEqual(scope_a["project_root"], str(project_a.resolve()))

    def test_session_command_shapes(self):
        base = {"protocol": "codex", "output_file": "/tmp/codex-out.txt"}
        cmd, _ = dispatch.build_cli_command("codex_ro", "prompt", "/fake/codex", task_kind="code", task_profile="development", session=base)
        self.assertEqual(cmd[:4], ["/fake/codex", "exec", "--skip-git-repo-check", "--sandbox"])
        self.assertIn("--json", cmd)
        self.assertIn("-o", cmd)
        self.assertEqual(cmd[-1], "prompt")
        resume = {**base, "resume_session_id": "11111111-1111-4111-8111-111111111111"}
        cmd, _ = dispatch.build_cli_command("codex_ro", "prompt", "/fake/codex", task_kind="code", task_profile="development", session=resume)
        self.assertEqual(cmd[:3], ["/fake/codex", "exec", "resume"])
        self.assertNotIn("--sandbox", cmd)
        self.assertIn('sandbox_mode="read-only"', cmd)
        self.assertIn("11111111-1111-4111-8111-111111111111", cmd)
        self.assertEqual(cmd[-1], "prompt")

        cid = "22222222-2222-4222-8222-222222222222"
        cmd, _ = dispatch.build_cli_command(
            "claude", "prompt", "/fake/claude", task_kind="code", task_profile="development",
            add_dirs=["/tmp"], allowed_tools=["Read"],
            session={"protocol": "claude", "new_session_id": cid},
        )
        self.assertIn("--session-id", cmd)
        self.assertIn(cid, cmd)
        self.assertEqual(cmd[-2:], ["--", "prompt"])
        self.assertLess(cmd.index("--session-id"), cmd.index("--"))
        cmd, _ = dispatch.build_cli_command(
            "claude", "prompt", "/fake/claude", task_kind="code", task_profile="development",
            session={"protocol": "claude", "resume_session_id": cid},
        )
        self.assertIn("--resume", cmd)
        self.assertNotIn("--session-id", cmd)
        self.assertIn(cid, cmd)

    def test_pi_and_agy_session_command_shapes(self):
        cid = "44444444-4444-4444-8444-444444444444"
        cmd, _ = dispatch.build_cli_command(
            "gemini_pi", "prompt", "/fake/gemini_pi", task_kind="research", task_profile="research",
            session={"protocol": "pi", "new_session_id": cid},
        )
        self.assertEqual(cmd[0], "/fake/gemini_pi")
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")
        self.assertIn("--mode", cmd)
        self.assertIn("json", cmd)
        self.assertIn("--print", cmd)
        self.assertEqual(cmd[cmd.index("--session-id") + 1], cid)
        self.assertEqual(cmd[-1], "prompt")

        cmd, _ = dispatch.build_cli_command(
            "gemini_pi", "prompt", "/fake/gemini_pi", task_kind="planning", task_profile="requirements",
            session={"protocol": "pi", "resume_session_id": cid},
        )
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")
        self.assertEqual(cmd[cmd.index("--session-id") + 1], cid)
        self.assertEqual(cmd[-1], "prompt")

        cmd, _ = dispatch.build_cli_command(
            "agy_rw", "prompt", "/fake/agy", task_kind="code", task_profile="development",
            session={"protocol": "agy"},
        )
        self.assertEqual(cmd[:6], ["/fake/agy", "--mode", "auto", "--sandbox", "--print", "prompt"])
        self.assertEqual(cmd[-2:], ["--output-format", "json"])
        self.assertNotIn("--conversation", cmd)

        cmd, _ = dispatch.build_cli_command(
            "agy_rw", "prompt", "/fake/agy", task_kind="code", task_profile="development",
            session={"protocol": "agy", "resume_session_id": cid},
        )
        self.assertEqual(cmd[:6], ["/fake/agy", "--mode", "auto", "--sandbox", "--print", "prompt"])
        self.assertEqual(cmd[cmd.index("--conversation") + 1], cid)
        self.assertEqual(cmd[-2:], ["--conversation", cid])

    def test_gemini_pi_no_min_timeout_and_process_group_cleanup(self):
        specs = dispatch._cli_specs()
        self.assertEqual(dispatch._effective_timeout_sec(specs["gemini_pi"], 300), 300)
        self.assertEqual(dispatch._effective_timeout_sec(specs["gemini_pi"], 700), 700)
        self.assertIsNone(dispatch._effective_timeout_sec(specs["gemini_pi"], None))
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            command = ["/bin/sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"]
            with self.assertRaises(subprocess.TimeoutExpired):
                dispatch._run_command(
                    command, cwd=tmp, env=os.environ.copy(), timeout_sec=1
                )
            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text().strip())
            deadline = time.time() + 3
            alive = True
            while time.time() < deadline:
                try:
                    probe = subprocess.run(
                        ["ps", "-p", str(child_pid), "-o", "stat="],
                        capture_output=True,
                        text=True,
                    )
                    state = probe.stdout.strip()
                    alive = bool(state) and not state.startswith("Z")
                except PermissionError:
                    alive = dispatch.monitor._pid_alive(child_pid)
                if not alive:
                    break
                time.sleep(0.1)
            self.assertFalse(alive, f"child process {child_pid} survived timeout")


class BoundDispatchTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "project"
        self.project.mkdir()
        for patcher in (
            patch.object(sessions, "BINDINGS_FILE", Path(self.temp.name) / "sessions" / "bindings.json"),
            patch.object(dispatch.quota, "COOLDOWN_FILE", Path(self.temp.name) / "quota.json"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _codex_run(self, cmd, **kwargs):
        output_path = Path(cmd[cmd.index("-o") + 1])
        output_path.write_text("codex says hi", encoding="utf-8")
        thread_id = "11111111-1111-4111-8111-111111111111"
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": thread_id}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3}}),
        ]) + "\n"
        return Mock(returncode=0, stdout=stdout, stderr="")

    def test_codex_binding_reuses_session_and_isolates_main_sessions(self):
        with patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._codex_run) as run:
            first = dispatch.dispatch_cli(
                "codex_ro", "first", cwd=str(self.project), task_kind="code", task_profile="development",
                main_cli="deepseek", main_session_id="main-1", terminal=False,
            )
            second = dispatch.dispatch_cli(
                "codex_ro", "second", cwd=str(self.project), task_kind="code", task_profile="development",
                main_cli="deepseek", main_session_id="main-1", terminal=False,
            )
            other = dispatch.dispatch_cli(
                "codex_ro", "third", cwd=str(self.project), task_kind="code", task_profile="development",
                main_cli="deepseek", main_session_id="main-2", terminal=False,
            )
        self.assertEqual((first, second, other), ("codex says hi", "codex says hi", "codex says hi"))
        self.assertEqual(run.call_count, 3)
        fresh_cmd = run.call_args_list[0].args[0]
        resume_cmd = run.call_args_list[1].args[0]
        other_cmd = run.call_args_list[2].args[0]
        self.assertNotIn("resume", fresh_cmd)
        self.assertEqual(resume_cmd[1:3], ["exec", "resume"])
        self.assertIn("11111111-1111-4111-8111-111111111111", resume_cmd)
        self.assertNotIn("resume", other_cmd)
        bindings = sessions.list_bindings()
        self.assertEqual(len(bindings), 2)
        first_binding = next(item for item in bindings if item["main_session_id"] == "main-1")
        self.assertEqual(first_binding["turns"], 2)
        self.assertEqual(first_binding["session_id"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(first_binding["usage_totals"]["input_tokens"], 20)

    def _claude_run(self, cmd, **kwargs):
        if "--session-id" in cmd:
            sid = cmd[cmd.index("--session-id") + 1]
        else:
            sid = cmd[cmd.index("--resume") + 1]
        return Mock(returncode=0, stdout=json.dumps({
            "type": "result",
            "result": "claude says hi",
            "session_id": sid,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": 1, "output_tokens": 2},
        }), stderr="")

    def test_claude_binding_reuses_and_records_usage(self):
        with patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._claude_run) as run:
            first = dispatch.dispatch_cli(
                "claude", "first", cwd=str(self.project), reviewer="deepseek", task_kind="code", task_profile="development",
                main_cli="codex", main_session_id="claude-main-1", terminal=False,
            )
            second = dispatch.dispatch_cli(
                "claude", "second", cwd=str(self.project), reviewer="deepseek", task_kind="code", task_profile="development",
                main_cli="codex", main_session_id="claude-main-1", terminal=False,
            )
        self.assertEqual((first, second), ("claude says hi", "claude says hi"))
        first_cmd = run.call_args_list[0].args[0]
        second_cmd = run.call_args_list[1].args[0]
        self.assertIn("--session-id", first_cmd)
        self.assertIn("--output-format", first_cmd)
        generated_id = first_cmd[first_cmd.index("--session-id") + 1]
        self.assertEqual(second_cmd[second_cmd.index("--resume") + 1], generated_id)
        binding = sessions.list_bindings()[0]
        self.assertEqual(binding["session_id"], generated_id)
        self.assertEqual(binding["turns"], 2)
        self.assertEqual(binding["usage_totals"]["output_tokens"], 4)

    def _pi_fixture_session_id(self, cmd):
        if "--session" in cmd:
            return Path(cmd[cmd.index("--session") + 1]).stem.removeprefix("fixture_")
        sid = cmd[cmd.index("--session-id") + 1]
        folder = self.project / ".pi" / "agent" / "sessions" / "--test--"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"fixture_{sid}.jsonl").write_text(json.dumps({"type": "session", "id": sid}) + "\n")
        return sid

    def _pi_run(self, cmd, **kwargs):
        sid = self._pi_fixture_session_id(cmd)
        message = {
            "role": "assistant",
            "content": [{"type": "text", "text": "gemini_pi says hi"}],
            "usage": {"input": 12, "output": 3, "cacheRead": 2, "cacheWrite": 0, "totalTokens": 17},
            "stopReason": "stop",
        }
        stdout = "\n".join([
            json.dumps({"type": "session", "version": 3, "id": sid, "timestamp": 1}),
            json.dumps({"type": "message_end", "message": message}),
            json.dumps({"type": "agent_end", "messages": [message]}),
        ]) + "\n"
        return Mock(returncode=0, stdout=stdout, stderr="")

    def test_pi_binding_reuses_session_id_and_routes_thinking(self):
        with patch.object(Path, "home", return_value=self.project), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/gemini_pi"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._pi_run) as run:
            first = dispatch.dispatch_cli(
                "gemini_pi", "first", cwd=str(self.project), reviewer="deepseek",
                task_kind="research", task_profile="research", task_id="task-pi-1",
                main_cli="deepseek", main_session_id="pi-main-1", terminal=False,
            )
            mismatch = dispatch.dispatch_cli(
                "gemini_pi", "changed effort", cwd=str(self.project), reviewer="deepseek",
                task_kind="planning", task_profile="requirements", effort="low", task_id="task-pi-1",
                main_cli="deepseek", main_session_id="pi-main-1", terminal=False,
            )
            second = dispatch.dispatch_cli(
                "gemini_pi", "second", cwd=str(self.project), reviewer="deepseek",
                task_kind="research", task_profile="research", task_id="task-pi-1",
                main_cli="deepseek", main_session_id="pi-main-1", terminal=False,
            )
        first_cmd = run.call_args_list[0].args[0]
        second_cmd = run.call_args_list[1].args[0]
        session_id = first_cmd[first_cmd.index("--session-id") + 1]
        self.assertIn("gemini_pi says hi", first)
        self.assertIn(f"[session_id: {session_id}]", first)
        self.assertIn("gemini_pi says hi", second)
        self.assertIn(f"[session_id: {session_id}]", second)
        self.assertEqual(first_cmd[first_cmd.index("--thinking") + 1], "medium")
        self.assertIn("禁止手动指定 model / effort", mismatch)
        self.assertEqual(second_cmd[second_cmd.index("--thinking") + 1], "medium")
        self.assertEqual(self._pi_fixture_session_id(second_cmd), session_id)
        binding = sessions.list_bindings()[0]
        self.assertEqual(binding["session_id"], session_id)
        self.assertEqual(binding["turns"], 2)
        self.assertEqual(binding["usage_totals"]["input_tokens"], 24)
        self.assertEqual(binding["usage_totals"]["cached_input_tokens"], 4)
        self.assertEqual(binding["usage_totals"]["output_tokens"], 6)

    def test_pi_timeout_persists_session_and_resumes_same_id(self):
        calls = []
        message = {
            "role": "assistant",
            "content": [{"type": "text", "text": "resumed ok"}],
            "usage": {"input": 5, "output": 2, "cacheRead": 0, "cacheWrite": 0},
            "stopReason": "stop",
        }

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            sid = self._pi_fixture_session_id(cmd)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout_sec") or 0)
            stdout = "\n".join([
                json.dumps({"type": "session", "version": 3, "id": sid, "timestamp": 1}),
                json.dumps({"type": "message_end", "message": message}),
            ]) + "\n"
            return Mock(returncode=0, stdout=stdout, stderr="")

        with patch.object(Path, "home", return_value=self.project), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/gemini_pi"), \
             patch.object(dispatch, "_run_command", side_effect=fake_run):
            first = dispatch.dispatch_cli(
                "gemini_pi", "first", cwd=str(self.project), reviewer="deepseek",
                task_kind="planning", task_profile="requirements", task_id="task-pi-timeout",
                main_cli="deepseek", main_session_id="pi-timeout-1",
                timeout_sec=700, terminal=False,
            )
            first_sid = calls[0][0][calls[0][0].index("--session-id") + 1]
            self.assertTrue(first.startswith("[ERROR]"), first)
            self.assertIn("执行超时", first)
            self.assertIn(f"[session_id: {first_sid}]", first)
            binding = sessions.list_bindings()[0]
            self.assertEqual(binding["session_id"], first_sid)
            self.assertIn("timeout", binding["last_error"])
            self.assertEqual(binding["turns"], 0)
            second = dispatch.dispatch_cli(
                "gemini_pi", "second", cwd=str(self.project), reviewer="deepseek",
                task_kind="planning", task_profile="requirements", task_id="task-pi-timeout",
                main_cli="deepseek", main_session_id="pi-timeout-1",
                timeout_sec=700, terminal=False,
            )
        second_cmd = calls[1][0]
        self.assertIn("resumed ok", second)
        self.assertIn("--session", second_cmd)
        self.assertEqual(self._pi_fixture_session_id(second_cmd), first_sid)
        binding = sessions.list_bindings()[0]
        self.assertEqual(binding["session_id"], first_sid)
        self.assertEqual(binding["turns"], 1)
        self.assertIsNone(binding["last_error"])

    def _agy_run(self, cmd, **kwargs):
        sid = cmd[cmd.index("--conversation") + 1] if "--conversation" in cmd else (
            "55555555-5555-4555-8555-555555555555"
        )
        return Mock(
            returncode=0,
            stdout=json.dumps({
                "conversation_id": sid,
                "status": "SUCCESS",
                "response": "agy says hi",
                "usage": {"input_tokens": 8, "output_tokens": 2, "cache_read_tokens": 1},
            }),
            stderr="",
        )

    def test_agy_binding_reuses_conversation_id(self):
        with patch.object(dispatch, "resolve_bin", return_value="/fake/agy"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._agy_run) as run:
            first = dispatch.dispatch_cli(
                "agy_rw", "first", cwd=str(self.project), reviewer="deepseek",
                task_kind="code", task_profile="development", main_cli="deepseek", main_session_id="agy-main-1", terminal=False,
            )
            second = dispatch.dispatch_cli(
                "agy_rw", "second", cwd=str(self.project), reviewer="deepseek",
                task_kind="code", task_profile="development", main_cli="deepseek", main_session_id="agy-main-1", terminal=False,
            )
        first_cmd = run.call_args_list[0].args[0]
        second_cmd = run.call_args_list[1].args[0]
        self.assertIn("agy says hi", first)
        self.assertIn("[session_id: 55555555-5555-4555-8555-555555555555]", first)
        self.assertIn("agy says hi", second)
        self.assertNotIn("--conversation", first_cmd)
        self.assertEqual(
            second_cmd[second_cmd.index("--conversation") + 1],
            "55555555-5555-4555-8555-555555555555",
        )
        self.assertEqual(first_cmd[:5], ["/fake/agy", "--mode", "auto", "--sandbox", "--print"])
        self.assertTrue(first_cmd[5].endswith("first"))
        binding = sessions.list_bindings()[0]
        self.assertEqual(binding["session_id"], "55555555-5555-4555-8555-555555555555")
        self.assertEqual(binding["turns"], 2)

    def test_task_adoption_uses_native_resume_for_codex_claude_and_agy(self):
        cases = (
            ("codex_ro", "deepseek", None, self._codex_run, "resume"),
            ("claude", "codex", "deepseek", self._claude_run, "--resume"),
            ("agy_rw", "deepseek", "deepseek", self._agy_run, "--conversation"),
        )
        home = self.project / "fake-home"
        db = self._agy_db_path(home)
        db.parent.mkdir(parents=True)
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE fixture(id INTEGER)")
        for member, main, reviewer, run_cli, resume_flag in cases:
            with self.subTest(member=member), \
                 patch.object(Path, "home", return_value=home), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/worker"), \
                 patch.object(dispatch.subprocess, "run", side_effect=run_cli) as run:
                options = dict(cwd=str(self.project), task_kind="code", task_profile="development", reviewer=reviewer,
                               main_cli=main, task_id="shared", terminal=False)
                first = dispatch.dispatch_cli(member, "first", main_session_id="task-main-1", **options)
                self.assertNotIn("[ERROR]", first)
                sid = sessions.get_task_session("shared", worker=member)["session_id"]
                followup = dispatch.dispatch_cli(member, "next", main_session_id="task-main-2", **options)
                self.assertNotIn("[ERROR]", followup)
                self.assertEqual(run.call_count, 2)
                self.assertIn(resume_flag, run.call_args.args[0])
                self.assertIn(sid, run.call_args.args[0])
                if member == "agy_rw":
                    row = sessions.get_task_session("shared", worker=member)
                    self.assertEqual(
                        (row["protocol"], row["mode"], row["session_file"]), ("agy", "workspace-write", str(db.resolve())),
                    )
        self.assertEqual(len(sessions.list_task_sessions(task_id="shared")), 3)

    @staticmethod
    def _agy_db_path(home):
        return home / ".gemini/antigravity/conversations/55555555-5555-4555-8555-555555555555.db"

    def test_agy_task_resume_rejects_missing_invalid_and_symlink_db(self):
        home = self.project / "fake-home"
        db = self._agy_db_path(home)
        db.parent.mkdir(parents=True)
        db.with_suffix(".db-wal").touch()
        with patch.object(Path, "home", return_value=home), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/agy"), \
             patch.object(dispatch.subprocess, "run", side_effect=self._agy_run) as run:
            options = dict(cwd=str(self.project), task_kind="code", task_profile="development", reviewer="deepseek",
                           main_cli="deepseek", main_session_id="agy-main", task_id="agy-task", terminal=False)
            self.assertIn("agy says hi", dispatch.dispatch_cli("agy_rw", "start", **options))
            self.assertIn("找不到 agy 会话 DB", dispatch.dispatch_cli("agy_rw", "next", **options))
            db.write_bytes(b"SQLite format 3\x00")
            self.assertIn("文件头无效", dispatch.dispatch_cli("agy_rw", "next", **options))
            with patch.object(Path, "open", side_effect=PermissionError):
                with self.assertRaisesRegex(ValueError, "文件头不可读"):
                    dispatch._agy_resume_file(db.stem)
            db.unlink()
            outside = self.project / db.name
            with sqlite3.connect(outside) as conn:
                conn.execute("CREATE TABLE fixture(id INTEGER)")
            db.symlink_to(outside)
            self.assertIn("找不到 agy 会话 DB", dispatch.dispatch_cli("agy_rw", "next", **options))
            with self.assertRaises(ValueError):
                dispatch._find_task_session_file("agy", "../" + db.stem)
            run.assert_called_once()

    def test_resume_failure_invalidates_and_rebuilds_once(self):
        specs = dispatch._cli_specs()
        key, scope = sessions.binding_scope(
            ("codex", "main-x"), "claude", specs["claude"], str(self.project)
        )
        old_id = "33333333-3333-4333-8333-333333333333"
        sessions.update_success(key, scope, old_id)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "--resume" in cmd:
                return Mock(returncode=1, stdout="", stderr="No conversation found with session ID: old")
            sid = cmd[cmd.index("--session-id") + 1]
            return Mock(returncode=0, stdout=json.dumps({"result": "rebuilt ok", "session_id": sid}), stderr="")

        with patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", side_effect=fake_run):
            result = dispatch.dispatch_cli(
                "claude", "task", cwd=str(self.project), reviewer="deepseek", task_kind="code", task_profile="development",
                main_cli="codex", main_session_id="main-x", terminal=False,
            )
        self.assertEqual(result, "rebuilt ok")
        self.assertEqual(len(calls), 2)
        self.assertIn("--resume", calls[0])
        self.assertIn("--session-id", calls[1])
        binding = sessions.get_binding(key)
        self.assertEqual(binding["status"], "active")
        self.assertNotEqual(binding["session_id"], old_id)
        self.assertTrue(binding["last_rebuilt_reason"].startswith("resume_failed:"))

    def test_active_main_survives_omitted_identity_and_switches_on_claim(self):
        counter = 0
        calls = []

        def fake_run(cmd, **kwargs):
            nonlocal counter
            calls.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text("codex ok", encoding="utf-8")
            if "resume" in cmd:
                sid = cmd[-2]
            else:
                counter += 1
                sid = f"00000000-0000-4000-8000-{counter:012d}"
            return Mock(returncode=0, stdout=json.dumps({"type": "thread.started", "thread_id": sid}), stderr="")

        with patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), \
             patch.object(dispatch.subprocess, "run", side_effect=fake_run):
            dispatch.dispatch_cli(
                "codex_ro", "one", cwd=str(self.project), task_kind="code", task_profile="development",
                main_cli="deepseek", main_session_id="main-A", terminal=False,
            )
            dispatch.dispatch_cli("codex_ro", "two", cwd=str(self.project), task_kind="code", task_profile="development", terminal=False)
            dispatch.dispatch_cli(
                "codex_ro", "three", cwd=str(self.project), task_kind="code", task_profile="development",
                main_cli="deepseek", main_session_id="main-B", terminal=False,
            )
            dispatch.dispatch_cli("codex_ro", "four", cwd=str(self.project), task_kind="code", task_profile="development", terminal=False)
        self.assertEqual(len(calls), 4)
        self.assertNotIn("resume", calls[0])
        self.assertEqual(calls[1][1:3], ["exec", "resume"])
        self.assertNotIn("resume", calls[2])
        self.assertEqual(calls[3][1:3], ["exec", "resume"])
        active = sessions.active_main_info()
        self.assertEqual((active["main_cli"], active["main_session_id"]), ("deepseek", "main-B"))
        bindings = {item["main_session_id"]: item for item in sessions.list_bindings()}
        self.assertEqual(set(bindings), {"main-A", "main-B"})
        self.assertEqual(bindings["main-A"]["turns"], 2)
        self.assertEqual(bindings["main-B"]["turns"], 2)
        self.assertNotEqual(bindings["main-A"]["session_id"], bindings["main-B"]["session_id"])

    def test_sessions_cli_claim_and_status(self):
        with redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["sessions", "claim", "--main-cli", "deepseek", "--session-id", "sid-cli", "--json"])
        self.assertEqual(rc, 0)
        claimed = json.loads(output.getvalue())
        self.assertTrue(claimed["ok"])
        self.assertEqual(claimed["active_main"]["main_session_id"], "sid-cli")
        with redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["sessions", "status", "--json"])
        self.assertEqual(rc, 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["active_main"]["main_cli"], "deepseek")
        self.assertEqual(status["active_main"]["main_session_id"], "sid-cli")

    def test_sessions_usage_summary(self):
        specs = dispatch._cli_specs()
        key, scope = sessions.binding_scope(
            ("deepseek", "main-usage"), "codex_ro", specs["codex_ro"], str(self.project)
        )
        sessions.update_success(
            key, scope, "11111111-1111-4111-8111-111111111111",
            usage={"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10},
        )
        sessions.update_success(
            key, scope, "11111111-1111-4111-8111-111111111111",
            usage={"input_tokens": 50, "cached_input_tokens": 40, "output_tokens": 5},
        )
        summary = sessions.usage_summary()
        self.assertEqual(len(summary), 1)
        row = summary[0]
        self.assertEqual(row["turns"], 2)
        self.assertEqual(row["input_tokens"], 150)
        self.assertEqual(row["cached_input_tokens"], 120)
        self.assertEqual(row["output_tokens"], 15)
        self.assertEqual(row["cache_hit_ratio"], 0.8)
        self.assertEqual(row["input_tokens_per_turn"], 75.0)
        with redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["sessions", "usage", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["usage"][0]["input_tokens"], 150)

        # Net cache semantics for AGY (cache_read_tokens), DeepSeek (cacheReadTokens), and Pi (_input_excludes_cache)
        agy_key, agy_scope = sessions.binding_scope(
            ("deepseek", "main-usage-agy"), "agy_ro", specs["agy_ro"], str(self.project)
        )
        sessions.update_success(
            agy_key, agy_scope, "55555555-5555-4555-8555-555555555555",
            usage={"input_tokens": 60, "cache_read_tokens": 40, "output_tokens": 10},
        )
        sessions.update_success(
            agy_key, agy_scope, "55555555-5555-4555-8555-555555555555",
            usage={"input_tokens": 20, "cache_read_tokens": 120, "output_tokens": 5},
        )
        pi_key, pi_scope = sessions.binding_scope(
            ("deepseek", "main-usage-pi"), "gemini_pi", specs["gemini_pi"], str(self.project)
        )
        sessions.update_success(
            pi_key, pi_scope, "44444444-4444-4444-8444-444444444444",
            usage={"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 8, "_input_excludes_cache": True},
        )
        deepseek_key, deepseek_scope = sessions.binding_scope(
            ("codex", "main-usage-deepseek"), "grok_ro", specs["grok_ro"], str(self.project)
        )
        sessions.update_success(
            deepseek_key, deepseek_scope, "66666666-6666-4666-8666-666666666666",
            usage={"inputTokens": 30, "cacheReadTokens": 70, "outputTokens": 12},
        )
        by_main = {item["main_session_id"]: item for item in sessions.usage_summary()}
        # AGY: uncached=80, cached=160 -> total_input=240, ratio=160/240=0.6667 (<= 1.0)
        self.assertEqual(by_main["main-usage-agy"]["input_tokens"], 240)
        self.assertEqual(by_main["main-usage-agy"]["cached_input_tokens"], 160)
        self.assertEqual(by_main["main-usage-agy"]["cache_hit_ratio"], 0.6667)
        self.assertEqual(by_main["main-usage-agy"]["input_tokens_per_turn"], 120.0)
        # Pi: uncached=80, cached=20 (_input_excludes_cache) -> total_input=100, ratio=0.2
        self.assertEqual(by_main["main-usage-pi"]["input_tokens"], 100)
        self.assertEqual(by_main["main-usage-pi"]["cached_input_tokens"], 20)
        self.assertEqual(by_main["main-usage-pi"]["cache_hit_ratio"], 0.2)
        # DeepSeek camelCase: uncached=30, cached=70 -> total_input=100, ratio=0.7
        self.assertEqual(by_main["main-usage-deepseek"]["input_tokens"], 100)
        self.assertEqual(by_main["main-usage-deepseek"]["cached_input_tokens"], 70)
        self.assertEqual(by_main["main-usage-deepseek"]["cache_hit_ratio"], 0.7)
        # Codex gross semantics remain unchanged (150 total, 120 cached -> 0.8)
        self.assertEqual(by_main["main-usage"]["input_tokens"], 150)
        self.assertEqual(by_main["main-usage"]["cache_hit_ratio"], 0.8)

    def test_async_job_resolves_active_main_before_spawn(self):
        sessions.set_active_main(("deepseek", "sid-async"))
        captured = {}

        def fake_spawn(payload, limit):
            captured.update(payload)
            return "job-key", None

        with patch.object(reviews, "_spawn_job", side_effect=fake_spawn), \
             patch.object(reviews, "_attach_artifacts", side_effect=lambda payload, key: payload):
            result = reviews.start_job(
                "cli", member="claude", prompt="task", reviewer="deepseek", task_kind="code", task_profile="development",
                cwd=str(self.project),
            )
        self.assertEqual(result["job_id"], "job-key")
        self.assertEqual(captured["request"]["main_cli"], "deepseek")
        self.assertEqual(captured["request"]["main_session_id"], "sid-async")

    def test_no_main_identity_keeps_legacy_one_shot(self):
        with patch.dict(os.environ, COWORK_ACTIVE_PM="codex"), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
             patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=0, stdout="ok", stderr="")) as run:
            self.assertEqual(
                dispatch.dispatch_cli("claude", "task", cwd=str(self.project), reviewer="deepseek", task_kind="code", task_profile="development", terminal=False),
                "ok",
            )
        self.assertNotIn("--session-id", run.call_args.args[0])
        self.assertFalse(sessions.BINDINGS_FILE.exists())

    def test_partial_main_identity_rejected_before_spawn(self):
        with patch.object(dispatch, "resolve_bin") as resolve, \
             patch.object(dispatch.subprocess, "run") as run:
            err = dispatch.dispatch_cli(
                "claude", "task", cwd=str(self.project), reviewer="deepseek", task_kind="code", task_profile="development",
                main_cli="deepseek",
            )
        self.assertIn("[ERROR]", err)
        self.assertIn("main_session_id", err)
        resolve.assert_not_called()
        run.assert_not_called()

    def test_async_start_job_validates_main_identity(self):
        with patch.object(reviews, "STATE_DIR", Path(self.temp.name) / "reviews"), \
             patch.object(reviews.quota, "COOLDOWN_FILE", Path(self.temp.name) / "quota2.json"), \
             patch.object(reviews.subprocess, "Popen") as popen:
            result = reviews.start_job(
                "cli", member="claude", prompt="task", reviewer="deepseek", task_kind="code", task_profile="development",
                main_cli="deepseek",
            )
        self.assertIn("error", result)
        self.assertIn("main_session_id", result["error"])
        popen.assert_not_called()

    def test_unsupported_protocol_has_no_binding(self):
        specs = dispatch._cli_specs()
        self.assertEqual(sessions.protocol_for(specs["codex_ro"]), "codex")
        self.assertEqual(sessions.protocol_for(specs["claude"]), "claude")
        self.assertEqual(sessions.protocol_for(specs["gemini_pi"]), "pi")
        self.assertEqual(sessions.protocol_for(specs["agy_rw"]), "agy")
        self.assertIsNone(sessions.protocol_for({"cli_cfg": {}}))


if __name__ == "__main__":
    unittest.main()
