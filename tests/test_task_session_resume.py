import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, config, dispatch, sessions, terminal
from tests._helpers import patch_unpaused_team


class TaskSessionRegistryTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_record_get_list_and_cli(self):
        entry = sessions.record_task_session(
            "task-1", member="gemini_pi", protocol="pi", session_id="11111111-1111-1111-1111-111111111111",
            session_file="/tmp/session.jsonl", cwd="/tmp/project", status="completed",
            model="gemini-pro", effort="low", prompt_chars=10,
        )
        self.assertEqual(entry["task_id"], "task-1")
        self.assertEqual(sessions.get_task_session(" task-1 ")["session_id"], "11111111-1111-1111-1111-111111111111")
        self.assertIsNone(sessions.get_task_session(None))
        self.assertEqual(len(sessions.list_task_sessions()), 1)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["sessions", "tasks", "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["tasks"][0]["task_id"], "task-1")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["sessions", "tasks", "--task-id", "task-1", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["task"]["protocol"], "pi")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["sessions", "tasks"]), 0)
        self.assertIn("task-1 -> gemini_pi/pi", out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["sessions", "tasks", "--task-id", "missing", "--json"]), 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])


    def test_v1_migrates_without_losing_other_workers_or_attempts(self):
        path = sessions.TASK_SESSIONS_FILE
        path.parent.mkdir(parents=True)
        previous = {
            "task_id": "shared", "member": "gemini_pi", "protocol": "pi",
            "cwd": str(path.parent), "model": "test-model", "effort": "low",
            "session_id": "old-pi", "status": "completed", "attempt_count": 1,
            "attempts": [{"session_id": "old-pi", "status": "completed"}],
        }
        path.write_text(json.dumps({"schema_version": 1, "tasks": {"shared": previous}}))
        old = sessions.get_task_session("shared", worker="gemini_pi")
        self.assertEqual(old["attempts"], previous["attempts"])
        sessions.record_task_session(
            "shared", member="codex_ro", worker_member="codex", protocol="codex",
            session_id="codex-session", cwd=str(path.parent),
        )
        self.assertEqual(json.loads(path.read_text())["schema_version"], 2)
        sessions.record_task_session(
            "shared", member="gemini_pi", protocol="pi", session_id="next-pi",
            cwd=str(path.parent), model="test-model", effort="low", note="fresh_session",
        )
        self.assertEqual(sessions.get_task_session("shared", worker="codex_ro")["session_id"], "codex-session")
        self.assertEqual(sessions.get_task_session("shared")["attempt_count"], 2)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["sessions", "tasks", "--task-id", "shared", "--json"]), 0)
        self.assertEqual({row["worker"] for row in json.loads(out.getvalue())["tasks"]}, {"codex_ro", "gemini_pi"})

    def test_selection_validates_cwd_mode_model_effort_and_rejects_duplicate_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            child = root / "child"
            child.mkdir()
            scope = dict(worker="codex_ro", worker_member="codex", protocol="codex",
                         mode="read-only", cwd=str(root), model="test-model", effort="low")
            sessions.record_task_session("shared", member="codex_ro", session_id="one", **scope)
            self.assertEqual(sessions.select_task_session("shared", **scope)["session_id"], "one")
            for field, value in (("cwd", str(child)), ("mode", "workspace-write"),
                                 ("model", "other"), ("effort", "high")):
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                    sessions.select_task_session("shared", **(scope | {field: value}))
            path = sessions.TASK_SESSIONS_FILE
            data = json.loads(path.read_text())
            data["tasks"]["additional"] = next(iter(data["tasks"].values())) | {"session_id": "two"}
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "多个会话候选"):
                sessions.select_task_session("shared", **scope)


class TaskSessionDiscoveryTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.root = sessions.TASK_SESSIONS_FILE.parent.parent
        root_patch = patch.object(config, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def _record(self, task_id, utc_time, *, brief=None):
        timestamp = datetime.fromisoformat(utc_time).replace(tzinfo=timezone.utc).timestamp()
        with patch.object(sessions, "_now", return_value=timestamp):
            entry = sessions.record_task_session(
                task_id, member="codex_rw", protocol="codex", session_id=f"session-{task_id}",
            )
        if brief is not None:
            folder = self.root / "tasks" / task_id
            folder.mkdir(parents=True)
            (folder / "brief.md").write_text(brief, encoding="utf-8")
        return entry

    def _cli(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            code = cli.main(["sessions", "tasks", *args])
        return code, out.getvalue()

    def test_search_case_insensitive_id_heading_and_first_line(self):
        self._record("M4-Alpha", "2026-12-20T02:00:00", brief="开工说明\n\n## Session Recovery ###\n")
        self._record("beta", "2026-12-20T03:00:00", brief="Plain Title\n正文")
        self._record("gamma", "2026-12-20T04:00:00", brief="")
        (self.root / "tasks/gamma/brief.md").write_bytes(b"\xff")
        for term, task_id, title in (
            ("m4-ALpha", "M4-Alpha", "Session Recovery"),
            ("session RECOVERY", "M4-Alpha", "Session Recovery"),
            ("plain TITLE", "beta", "Plain Title"),
            ("GAMMA", "gamma", None),
        ):
            with self.subTest(term=term):
                code, output = self._cli("--search", term, "--json")
                self.assertEqual(code, 0)
                row, = json.loads(output)["tasks"]
                self.assertEqual((row["task_id"], row["task_title"], row["session_id"]),
                                 (task_id, title, f"session-{task_id}"))

    def test_shanghai_day_boundaries_sort_and_limit(self):
        self._record("before", "2026-12-19T15:59:59")
        self._record("start", "2026-12-19T16:00:00")
        self._record("end", "2026-12-20T15:59:59.999999")
        self._record("after", "2026-12-20T16:00:00")
        def ids(**filters):
            return [row["task_id"] for row in sessions.search_task_sessions(**filters)]

        self.assertEqual(ids(since="2026-12-20"), ["after", "end", "start"])
        self.assertEqual(ids(until="2026-12-20"), ["end", "start", "before"])
        self.assertEqual(ids(since="2026-12-20", until="2026-12-20"), ["end", "start"])
        self.assertEqual(ids(since="2026-12-20", until="2026-12-20", limit=1), ["end"])

    def test_combined_filters_and_text_output(self):
        entry = self._record("M4", "2026-12-20T03:00:00", brief="# 恢复任务")
        self._record("other", "2026-12-20T04:00:00", brief="# 恢复任务")
        args = ("--task-id", "M4", "--search", "恢复", "--since", "2026-12-20",
                "--until", "2026-12-20", "--limit", "1")
        code, output = self._cli(*args, "--json")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["tasks"], [payload["task"]])
        self.assertEqual(payload["task"]["session_id"], "session-M4")
        code, output = self._cli(*args)
        self.assertEqual(code, 0)
        self.assertIn("title=恢复任务", output)
        self.assertIn(f'updated={entry["updated_at"]}', output)
        code, output = self._cli("--task-id", "m4", "--json")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])

    def test_missing_index_and_no_matches_are_read_only(self):
        code, output = self._cli("--search", "missing", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), {"ok": True, "tasks": []})
        self.assertFalse(sessions.TASK_SESSIONS_FILE.parent.exists())
        self._record("exists", "2026-12-20T00:00:00")
        code, output = self._cli("--search", "missing", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), {"ok": True, "tasks": []})

    def test_invalid_query_arguments(self):
        for option, value, field in (
            ("--since", "2026-02-30", "--since"),
            ("--until", "2026-1-01", "--until"),
            ("--until", "20261220", "--until"),
            ("--limit", "0", "--limit"),
        ):
            with self.subTest(option=option, value=value):
                code, output = self._cli(option, value, "--json")
                self.assertEqual(code, 1)
                self.assertIn(field, json.loads(output)["reason"])
                if option != "--limit":
                    self.assertIn("YYYY-MM-DD", json.loads(output)["reason"])
        code, output = self._cli("--since", "2026-12-21", "--until", "2026-12-20", "--json")
        self.assertEqual(code, 1)
        self.assertIn("不能晚于", json.loads(output)["reason"])

    def test_task_store_fsync_and_private_permissions(self):
        path = sessions.TASK_SESSIONS_FILE
        with patch.object(sessions.os, "fsync", wraps=os.fsync) as fsync:
            entry = self._record("durable", "2026-12-20T00:00:00")
        fsync.assert_called_once()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sessions.get_task_session("durable"), entry)

    def test_task_store_failure_keeps_old_index_and_removes_temp(self):
        path = sessions.TASK_SESSIONS_FILE
        self._record("original", "2026-12-20T00:00:00")
        old_content = path.read_bytes()
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation):
                with patch.object(sessions.os, operation, side_effect=OSError(operation)):
                    with self.assertRaisesRegex(OSError, operation):
                        self._record("failed", "2026-12-20T01:00:00")
                self.assertEqual(path.read_bytes(), old_content)
                self.assertEqual(list(path.parent.glob(".task-sessions-*")), [])


class TaskSessionInteractiveResumeTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.cwd = str(self.root)
        self.team = config.load_team()
        self.team["dispatch_prompts"]["member_prefixes"] = {}
        self.session_files: dict[str, Path] = {}
        self.opened_commands: list[str] = []

    def test_resume_commands_per_protocol(self):
        with patch.object(dispatch, "resolve_bin", side_effect=lambda name, **_: f"/fake/{name}"):
            pi_cmd = dispatch._interactive_command(
                "pi", executable=None, meta={"model": "gemini-pro", "effective_effort": "low"},
                cwd="/tmp", session_id="sid-1", resume=True,
            )
        self.assertIn("--session-id sid-1", pi_cmd)
        deepseek_cmd = dispatch._interactive_command(
            "deepseek", executable="/fake/ds", meta={"model": "deepseek-reasoner"},
            cwd="/tmp", session_id="sid-2", resume=True,
        )
        self.assertIn("--resume sid-2", deepseek_cmd)
        claude_cmd = dispatch._interactive_command(
            "claude", executable="/fake/claude", meta={"model": "gpt-5", "effective_effort": "medium"},
            cwd="/tmp", session_id="sid-3", resume=True,
        )
        self.assertIn("--resume sid-3", claude_cmd)
        self.assertNotIn("--session-id", claude_cmd)
        codex_cmd = dispatch._interactive_command(
            "codex", executable="/fake/codex", meta={"model": "gpt-5", "effective_effort": "low"},
            cwd="/tmp", session_id="sid-4", resume=True,
        )
        self.assertIn("resume sid-4", codex_cmd)


if __name__ == "__main__":
    unittest.main()
