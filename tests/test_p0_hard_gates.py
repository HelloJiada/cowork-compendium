"""Tests for P0-1 (paused member hard gate) and P0-2 (doctor venv re-exec + git-preflight)."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import manage
from cowork import budget, cli, config, dispatch, gate, monitor, quota, reviews, sessions


_SESSION_TMP = tempfile.TemporaryDirectory()
_SESSION_PATCH = None
_USAGE_PATCH = None
_MONITOR_PATCH = None


def setUpModule():
    global _SESSION_PATCH, _USAGE_PATCH, _MONITOR_PATCH
    _SESSION_PATCH = patch.object(
        sessions, "BINDINGS_FILE", Path(_SESSION_TMP.name) / "sessions" / "bindings.json"
    )
    _SESSION_PATCH.start()
    _USAGE_PATCH = patch.object(
        budget, "LEDGER_FILE", Path(_SESSION_TMP.name) / "usage" / "ledger.jsonl"
    )
    _USAGE_PATCH.start()
    _MONITOR_PATCH = patch.object(
        monitor, "MONITOR_DIR", Path(_SESSION_TMP.name) / "monitor"
    )
    _MONITOR_PATCH.start()


def tearDownModule():
    if _MONITOR_PATCH is not None:
        _MONITOR_PATCH.stop()
    if _USAGE_PATCH is not None:
        _USAGE_PATCH.stop()
    if _SESSION_PATCH is not None:
        _SESSION_PATCH.stop()
    _SESSION_TMP.cleanup()


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> None:
    run_env = dict(os.environ if env is None else env)
    run_env.setdefault("GIT_AUTHOR_NAME", "Test")
    run_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    run_env.setdefault("GIT_COMMITTER_NAME", "Test")
    run_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=run_env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class PausedMemberHardGateTests(unittest.TestCase):
    def test_retired_channels_are_rejected_even_with_fallback(self):
        for kind in gate.KINDS:
            for channel in ("local_qwen_image", "gemini_web"):
                with self.subTest(kind=kind, channel=channel), self.assertRaisesRegex(ValueError, "unknown channel"):
                    gate.check_dispatch(task_kind=kind, channel=channel, fallback_reason="quota_exhausted")

    def test_live_team_json_pauses_claude_and_blocks_gates(self) -> None:
        raw = json.loads(config.TEAM_FILE.read_text(encoding="utf-8"))
        live_paused = raw["members"]["claude"].get("paused") is True
        team = config.load_team()
        self.assertEqual(team["members"]["claude"].get("paused") is True, live_paused)

        st = cli.status()
        if live_paused:
            self.assertIn("claude", st["paused_members"])
        else:
            self.assertNotIn("claude", st["paused_members"])

        paused = copy.deepcopy(team)
        paused["members"]["antigravity"].pop("paused", None)
        paused["members"]["antigravity"].pop("paused_reason", None)
        paused["members"]["claude"]["paused"] = True
        paused["members"]["claude"]["paused_reason"] = "quota"

        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}):
            for member in ("claude", "claude_adb"):
                with self.assertRaisesRegex(ValueError, "is paused"):
                    gate.check_role(member, "deepseek", team=paused)
                with self.assertRaisesRegex(ValueError, "已暂停使用"):
                    quota.check_available(member, team=paused)

            with self.assertRaisesRegex(ValueError, "is paused"):
                gate.check_role("deepseek", "claude", team=paused)

            if live_paused:
                for member in ("claude", "claude_adb"):
                    with self.assertRaisesRegex(ValueError, "is paused"):
                        gate.check_role(member, "deepseek", team=team)
                    with self.assertRaisesRegex(ValueError, "已暂停使用"):
                        quota.check_available(member, team=team)
                with self.assertRaisesRegex(ValueError, "is paused"):
                    gate.check_role("agy_worker", "claude", team=team)

        self.assertTrue(gate.check_role("codex", "deepseek", team=team, main_cli="deepseek", main_session_id="test")["ok"])

    def test_paused_blocks_dispatch_and_reviews_and_unpaused_allows(self) -> None:
        paused = copy.deepcopy(config.load_team())
        paused["members"]["antigravity"].pop("paused", None)
        paused["members"]["antigravity"].pop("paused_reason", None)
        paused["members"]["claude"]["paused"] = True
        paused["members"]["claude"]["paused_reason"] = "quota"
        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}), \
             patch.object(config, "load_team", return_value=paused), \
             patch.object(gate, "load_team", return_value=paused), \
             patch.object(quota, "load_team", return_value=paused), \
             patch.object(dispatch, "load_team", return_value=paused), \
             patch.object(dispatch.subprocess, "run") as run_mock:
            for member in ("claude", "claude_adb"):
                res = dispatch.dispatch_cli(member, "implement feature", reviewer="deepseek", task_kind="code", task_profile="development")
                self.assertIn("[ERROR]", res)
                self.assertTrue("is paused" in res or "已暂停" in res, res)
            deepseek_res = dispatch.dispatch_deepseek("review diff", author="claude", task_kind="doc_review", task_profile="doc_review")
            self.assertIn("[ERROR]", deepseek_res)
            self.assertIn("is paused", deepseek_res)
            run_mock.assert_not_called()

        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}), \
             patch.object(gate, "load_team", return_value=paused), \
             patch.object(quota, "load_team", return_value=paused), \
             patch.object(config, "load_team", return_value=paused), \
             patch.object(dispatch, "load_team", return_value=paused), \
             patch.object(reviews, "database") as db_mock, patch.object(reviews.subprocess, "Popen") as popen_mock:
            job_res = reviews.start_job("cli", member="claude", prompt="implement", reviewer="deepseek", task_kind="code", task_profile="development")
            self.assertIn("error", job_res)
            self.assertTrue("is paused" in job_res["error"] or "已暂停" in job_res["error"], job_res)
            db_mock.assert_not_called()
            popen_mock.assert_not_called()

        unpaused = copy.deepcopy(paused)
        unpaused["policies"]["headless_allowed_members"] = ["claude", "deepseek"]
        unpaused["members"]["claude"].pop("paused", None)
        unpaused["members"]["claude"].pop("paused_reason", None)
        final_deepseek = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "PASS"})
        fake_proc = Mock(pid=99999)
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}), \
             patch.object(config, "load_team", return_value=unpaused), \
             patch.object(gate, "load_team", return_value=unpaused), \
             patch.object(quota, "load_team", return_value=unpaused), \
             patch.object(dispatch, "load_team", return_value=unpaused), \
             patch.object(quota, "COOLDOWN_FILE", Path(tmp) / "quota.json"), \
             patch.object(reviews, "STATE_DIR", Path(tmp)), \
             patch.object(reviews, "_ps", return_value="Mon Dec 15 15:00:00 2026"), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
             patch.object(reviews.subprocess, "Popen", return_value=fake_proc) as popen_mock, \
             patch.object(dispatch.subprocess, "run", side_effect=[
                 Mock(returncode=0, stdout="cli_ok", stderr=""),
                 Mock(returncode=0, stdout="adb_ok", stderr=""),
                 Mock(returncode=0, stdout=final_deepseek + "\n", stderr=""),
             ]) as run_mock:
            self.assertEqual(
                dispatch.dispatch_cli("claude", "implement feature", reviewer="deepseek", task_kind="code", task_profile="development", terminal=False),
                "cli_ok",
            )
            self.assertEqual(
                dispatch.dispatch_cli("claude_adb", "implement feature", reviewer="deepseek", task_kind="code", task_profile="development", terminal=False),
                "adb_ok",
            )
            self.assertEqual(
                dispatch.dispatch_deepseek("review diff", author="claude", task_kind="doc_review", task_profile="doc_review", terminal=False),
                "PASS",
            )
            self.assertEqual(run_mock.call_count, 3)
            started = reviews.start_job("cli", member="claude", prompt="implement", reviewer="deepseek", task_kind="code", task_profile="development")
            self.assertIn("job_id", started)
            self.assertNotIn("error", started)
            self.assertEqual(popen_mock.call_count, 1)

    def test_paused_schema_validation(self) -> None:
        base = config.load_team()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "team.json"

            bad_bool = copy.deepcopy(base)
            bad_bool["members"]["codex"]["paused"] = "yes"
            target.write_text(json.dumps(bad_bool), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "paused must be a boolean"):
                config.load_team(target)

            bad_reason = copy.deepcopy(base)
            bad_reason["members"]["codex"]["paused"] = True
            bad_reason["members"]["codex"]["paused_reason"] = "   "
            target.write_text(json.dumps(bad_reason), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "paused_reason must be a nonempty string"):
                config.load_team(target)

            orphan = copy.deepcopy(base)
            orphan["members"]["codex"]["paused"] = False
            orphan["members"]["codex"]["paused_reason"] = "leftover"
            target.write_text(json.dumps(orphan), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "paused_reason requires paused=true"):
                config.load_team(target)

            unpaused = copy.deepcopy(base)
            unpaused["members"]["antigravity"].pop("paused", None)
            unpaused["members"]["antigravity"].pop("paused_reason", None)
            unpaused["members"]["claude"].pop("paused", None)
            unpaused["members"]["claude"].pop("paused_reason", None)
            target.write_text(json.dumps(unpaused), encoding="utf-8")
            loaded = config.load_team(target)
            with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}):
                self.assertTrue(gate.check_role("claude", "deepseek", team=loaded)["ok"])
            quota.check_available("claude", path=Path(tmp) / "q.json", team=loaded)


class ManageVenvReexecTests(unittest.TestCase):
    def test_reexec_covers_check_and_doctor_only(self) -> None:
        for cmd in ("check", "doctor"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("COWORK_NO_REEXEC", None)
                with patch.object(manage.sys, "prefix", "/usr/local"), \
                     patch.object(manage.Path, "is_file", return_value=True), \
                     patch.object(manage.os, "access", return_value=True), \
                     patch.object(manage.os, "execv") as execv_mock:
                    manage._maybe_reexec_venv([cmd, "--json"])
                    self.assertEqual(execv_mock.call_count, 1)
                    called_argv = execv_mock.call_args[0][1]
                    self.assertEqual(called_argv[-2:], [cmd, "--json"])

        for cmd in ("status", "git-preflight", "route", "pm"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("COWORK_NO_REEXEC", None)
                with patch.object(manage.sys, "prefix", "/usr/local"), \
                     patch.object(manage.os, "execv") as execv_mock:
                    manage._maybe_reexec_venv([cmd, "--json"])
                    self.assertEqual(execv_mock.call_count, 0)

    def test_reexec_respects_no_reexec_guard(self) -> None:
        with patch.dict(os.environ, {"COWORK_NO_REEXEC": "1"}, clear=False), \
             patch.object(manage.sys, "prefix", "/usr/local"), \
             patch.object(manage.os, "execv") as execv_mock:
            manage._maybe_reexec_venv(["doctor"])
            self.assertEqual(execv_mock.call_count, 0)

    def test_system_python_doctor_reexecs_to_venv_without_type_error(self) -> None:
        has_venv = (ROOT / "tools" / ".venv" / "bin" / "python").is_file()
        sys_py = Path("/usr/bin/python3") if has_venv else Path(sys.executable)
        if not sys_py.is_file():
            sys_py = Path(sys.executable)
        if not sys_py.is_file():
            sys_py = Path(sys.executable)
        env = dict(os.environ)
        env.pop("COWORK_NO_REEXEC", None)
        proc = subprocess.run(
            [str(sys_py), "-B", str(ROOT / "manage.py"), "doctor", "--json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        payload = json.loads(proc.stdout)
        self.assertIn("python", payload)
        major, minor = (int(x) for x in payload["python"].split(".")[:2])
        self.assertGreaterEqual((major, minor), (3, 10))
        self.assertNotIn("TypeError", proc.stdout + proc.stderr)


class GitPreflightTests(unittest.TestCase):
    def _init_repo(self, root: Path) -> dict[str, str]:
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        _git(root, "init", env=env)
        (root / "src").mkdir()
        (root / "tests").mkdir()
        (root / "tools").mkdir()
        (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(root, "add", "src/app.py", env=env)
        return env

    def test_clean_and_untracked_core_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._init_repo(root)
            with patch.dict(os.environ, env, clear=True):
                clean = cli.git_preflight(root)
                self.assertTrue(clean["ok"])
                self.assertEqual(clean["ignored_core_files"], [])
                self.assertEqual(clean["untracked_core_files"], [])
                self.assertEqual(clean["secret_findings"], [])

                (root / "src" / "new_mod.py").write_text("y = 2\n", encoding="utf-8")
                res = cli.git_preflight(root)
                self.assertTrue(res["ok"])
                self.assertEqual(res["untracked_core_files"], ["src/new_mod.py"])

    def test_detects_global_gitignore_hidden_file_and_root_dir_and_ignores_noise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            env = self._init_repo(root)

            global_ignore = base / "global_ignore"
            global_ignore.write_text("tests\n__pycache__/\n.venv/\n.DS_Store\n", encoding="utf-8")
            global_cfg = base / "gitconfig"
            global_cfg.write_text(f"[core]\n\texcludesFile = {global_ignore}\n", encoding="utf-8")
            env["GIT_CONFIG_GLOBAL"] = str(global_cfg)

            (root / "tests" / "test_hidden_gate.py").write_text("pass\n", encoding="utf-8")
            (root / "src" / "__pycache__").mkdir()
            (root / "src" / "__pycache__" / "app.cpython-311.pyc").write_bytes(b"\x00\x01")
            (root / "tools" / ".venv" / "bin").mkdir(parents=True)
            (root / "tools" / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
            (root / "src" / ".DS_Store").write_bytes(b"junk")

            for root_dir in ("src/", "tests/", "config/", "tools/"):
                self.assertTrue(cli._is_core_preflight_path(root_dir), root_dir)

            with patch.dict(os.environ, env, clear=True):
                res = cli.git_preflight(root)
                self.assertFalse(res["ok"])
                self.assertIn("tests/", res["ignored_core_files"])
                self.assertIn("hint", res)

    def test_detects_secret_in_src_and_tests_without_echoing_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._init_repo(root)
            fake_secret = "sk-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
            (root / "src" / "leak.py").write_text(f'TOKEN = "{fake_secret}"\n', encoding="utf-8")
            (root / "tests" / "test_leak.py").write_text(f'TOKEN = "{fake_secret}"\n', encoding="utf-8")

            with patch.dict(os.environ, env, clear=True):
                res = cli.git_preflight(root)
                self.assertFalse(res["ok"])
                files = sorted(item["file"] for item in res["secret_findings"])
                self.assertEqual(files, ["src/leak.py", "tests/test_leak.py"])
                self.assertTrue(all(item["rule"] == "openai_like_key" for item in res["secret_findings"]))
                self.assertNotIn(fake_secret, json.dumps(res, ensure_ascii=False))

    def test_non_git_directory_returns_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = cli.git_preflight(Path(tmp))
            self.assertFalse(res["ok"])
            self.assertIn("error", res)


if __name__ == "__main__":
    unittest.main()
