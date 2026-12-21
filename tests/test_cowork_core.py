"""Unit tests for the Code-First src/cowork kernel."""

from __future__ import annotations

import json
import io
import os
from contextlib import redirect_stdout
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, config, dispatch, gate, locks
from tests._helpers import patch_unpaused_team


class ConfigTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_invalid_task_kinds_cli_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'team.json'
            path.write_text(json.dumps(dict(config.load_team(), task_kinds=[])), encoding='utf-8')
            proc = subprocess.run([sys.executable, '-B', '-c', '''
import sys
from pathlib import Path
from cowork import config
config.TEAM_FILE = Path(sys.argv[1])
from cowork import cli, gate
sys.exit(cli.main(['status', '--json']))
''', str(path)], cwd=SRC, capture_output=True, text=True)
        self.assertNotIn('Traceback', proc.stderr + proc.stdout)
        self.assertEqual(proc.returncode, 1)
        error = json.loads(proc.stdout)
        self.assertIs(error['ok'], False)
        self.assertIn('task_kinds', error['reason'])

    def test_single_source_of_truth_loads(self):
        raw = json.loads(config.TEAM_FILE.read_text(encoding="utf-8"))
        team = config.load_team(config.TEAM_FILE)
        self.assertEqual(team["schema_version"], 2)
        self.assertEqual(team["pm"], raw["pm"])
        self.assertIn(team["pm"], team["members"])
        self.assertEqual(team["pm_by_main_cli"]["deepseek"], "deepseek")
        self.assertIn("claude", team["members"])
        self.assertIn("deepseek", team["members"])
        self.assertEqual(config.resolve_member_id("claude_adb", team), "claude")
        self.assertEqual(config.resolve_member_id("codex_ro", team), "codex")
        with self.assertRaises(ValueError):
            config.resolve_member_id("nonexistent", team)

    def test_ds_alias_and_family(self):
        self.assertEqual(config.resolve_member_id("ds"), "deepseek")
        self.assertEqual(gate.check_role("xiaolongbao", "ds")["reviewer"], "deepseek")
        for author, reviewer in [("antigravity", "xiaolongbao"), ("ds", "deepseek")]:
            with self.assertRaises(ValueError):
                gate.check_role(author, reviewer)

    def test_member_lists_and_alias_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for field, member in (("aliases", "deepseek"), ("reviewer_families", "xiaolongbao")):
                for value in (None, [], "ds", [" "], [1]):
                    with self.subTest(field=field, value=value):
                        team = config.load_team()
                        team["members"][member][field] = value
                        path.write_text(json.dumps(team))
                        with self.assertRaisesRegex(ValueError, field):
                            config.load_team(path)
            for aliases in (["deepseek"], ["ds"], ["web", "web"]):
                with self.subTest(aliases=aliases):
                    team = config.load_team()
                    team["members"]["claude"]["aliases"] = aliases
                    path.write_text(json.dumps(team))
                    with self.assertRaisesRegex(ValueError, "duplicate"):
                        config.load_team(path)

    def test_gemini_reviewer_families(self):
        self.assertTrue(gate.check_role("xiaolongbao", "codex_ro")["ok"])
        team = config.load_team()
        team["members"]["xiaolongbao"]["reviewer_families"] = ["gpt"]
        with self.assertRaisesRegex(ValueError, "reviewer family"):
            gate.check_role("xiaolongbao", "deepseek", team=team)

    def test_code_dispatch_local_only(self):
        self.assertTrue(gate.check_dispatch(task_kind="code", channel="local_cli")["ok"])
        for channel in ("google_flow", "chatgpt_web", "gemini_web", "local_qwen_image"):
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                gate.check_dispatch(task_kind="code", channel=channel)

    def test_deepseek_author_required_except_research(self):
        with self.assertRaisesRegex(ValueError, "author"):
            dispatch.validate_deepseek_dispatch("task", task_kind="code")
        dispatch.validate_deepseek_dispatch("task", task_kind="code", author="codex")
        dispatch.validate_deepseek_dispatch("task", task_kind="research")

    def test_ds_and_legacy_commands(self):
        for name in ("ds", "deepseek"):
            exe = "/usr/local/bin/" + name
            command, _ = dispatch.build_deepseek_command(exe, "low")
            expected = [exe] + (["deepseek"] if name == "ds" else [])
            expected += ["--profile", "headless", "--patch", str(config.DEEPSEEK_PATCH_DIR / "low.yml"),
                         "--permission-mode", "read-only", "--json", "-"]
            self.assertEqual(command, expected)

    def test_doctor_alternatives(self):
        for missing, selected in [(set(), "ds"), ({"ds"}, "deepseek"), ({"deepseek"}, "ds"),
                                  ({"ds", "deepseek"}, None), ({"ego-browser"}, "ds")]:
            def resolve(name, **kwargs):
                return None if name in missing else name
            with patch.object(dispatch, "resolve_bin", side_effect=resolve), \
                 patch.object(cli, "_http_mcp_health", return_value={"ok": True}):
                self.assertEqual(dispatch.probe_team()["deepseek"]["executable"], selected)
                self.assertEqual(cli.doctor()["ok"], bool(selected and "ego-browser" not in missing))

    def test_deepseek_patches_present(self):
        for level in ("off", "low", "high", "max"):
            self.assertTrue((config.DEEPSEEK_PATCH_DIR / f"{level}.yml").is_file())

    def test_load_team_cache_returns_copies_and_invalidates_on_file_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'team.json'
            original = config.load_team()
            path.write_text(json.dumps(original), encoding='utf-8')
            real_load = json.load
            with patch.object(config.json, 'load', wraps=real_load) as read_json:
                first = config.load_team(path)
                first['members']['claude']['name'] = 'caller mutation'
                second = config.load_team(path)
                self.assertNotEqual(second['members']['claude']['name'], 'caller mutation')
                self.assertEqual(read_json.call_count, 1)

                changed = dict(original)
                changed['schema_version'] = 123
                path.write_text(json.dumps(changed), encoding='utf-8')
                third = config.load_team(path)
                self.assertEqual(third['schema_version'], 123)
                self.assertEqual(read_json.call_count, 2)


class LocksTests(unittest.TestCase):
    LEGACY_TEAM = {"pools": ["A", "B"]}

    def test_default_config_has_no_retired_pools(self):
        self.assertNotIn("pools", config.load_team())
        self.assertEqual(locks.list_locks()["pools"], {})
        self.assertEqual(cli.status()["locks"], {})

    def test_atomic_acquire_conflict_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            locks_dir = Path(tmp)
            st0 = locks.list_locks(locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertFalse(st0["pools"]["A"]["locked"])

            acq = locks.acquire_lock("A", "claude", "task-1", locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertTrue(acq["ok"])
            self.assertTrue(locks.list_locks(locks_dir=locks_dir, team=self.LEGACY_TEAM)["pools"]["A"]["locked"])

            conflict = locks.acquire_lock("A", "deepseek", "task-2", locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertFalse(conflict["ok"])
            self.assertEqual(conflict["holder"]["owner"], "claude")

            wrong_owner = locks.release_lock("A", owner="deepseek", locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertFalse(wrong_owner["ok"])

            rel = locks.release_lock("A", owner="claude", locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertTrue(rel["ok"])
            self.assertTrue(rel["released"])
            self.assertFalse(locks.list_locks(locks_dir=locks_dir, team=self.LEGACY_TEAM)["pools"]["A"]["locked"])

    def test_acquire_dry_run_does_not_create_lock_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            locks_dir = Path(tmp) / 'locks'
            result = locks.acquire_lock('A', 'claude', 'task', dry_run=True, locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertTrue(result['ok'])
            self.assertTrue(result['dry_run'])
            self.assertTrue(result['would_acquire'])
            self.assertFalse(result['locked'])
            self.assertEqual(Path(result['path']), locks_dir / 'A')
            self.assertFalse(locks_dir.exists())

    def test_acquire_dry_run_reports_conflict_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            locks_dir = Path(tmp)
            locks.acquire_lock('A', 'claude', 'first', locks_dir=locks_dir, team=self.LEGACY_TEAM)
            meta = locks_dir / 'A' / 'meta.json'
            before = meta.read_bytes()
            result = locks.acquire_lock('A', 'deepseek', 'second', dry_run=True, locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertFalse(result['ok'])
            self.assertTrue(result['locked'])
            self.assertFalse(result['would_acquire'])
            self.assertEqual(result['holder']['owner'], 'claude')
            self.assertEqual(meta.read_bytes(), before)

    def test_acquire_dry_run_validates_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            locks_dir = Path(tmp) / 'locks'
            for args in (('invalid', 'claude', 'task'), ('A', ' ', 'task'), ('A', 'claude', ' ')):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    locks.acquire_lock(*args, dry_run=True, locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertFalse(locks_dir.exists())

    def test_acquire_dry_run_detects_dangling_symlink_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            locks_dir = Path(tmp)
            target = locks_dir / 'A'
            target.symlink_to(locks_dir / 'absent')
            result = locks.acquire_lock('A', 'claude', 'task', dry_run=True, locks_dir=locks_dir, team=self.LEGACY_TEAM)
            self.assertFalse(result['would_acquire'])
            self.assertIsNone(result['holder'])
            self.assertTrue(target.is_symlink())


class DeliveryVerificationTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.task_dir = Path(scratch.name)
        for name in ('brief.md', 'thread.md', 'author.log', 'review.md'):
            (self.task_dir / name).write_text(name, encoding='utf-8')
        self.receipt = self.task_dir / 'verify.json'
        self.delivery = dict(task_dir=self.task_dir, task_kind='code', author='codex', reviewer='deepseek',
                             author_log=self.task_dir / 'author.log', review_file=self.task_dir / 'review.md')

    def test_verification_is_optional(self):
        self.receipt.write_text('{"ok": false}', encoding='utf-8')
        self.assertTrue(gate.check_delivery(**self.delivery)['ok'])

    def test_each_passing_verification_shape(self):
        for data in ({'ok': True}, {'tests': {'returncode': 0}}, {'returncode': 0},
                     {'ok': False, 'tests': {'returncode': 0}}):
            with self.subTest(data=data):
                self.receipt.write_text(json.dumps(data), encoding='utf-8')
                self.assertTrue(gate.check_delivery(**self.delivery, verify_evidence=self.receipt)['ok'])

    def test_rejects_invalid_verification_files(self):
        for path in ('', self.receipt, self.task_dir):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**self.delivery, verify_evidence=path)
        for content in (b'', b'{', b'[]', b'\xff', b'[' * 10000 + b']' * 10000):
            self.receipt.write_bytes(content)
            with self.subTest(content=content[:16]), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_verification_without_pass_signal(self):
        for data in ({}, {'ok': False}, {'ok': 1}, {'tests': {'returncode': 1}},
                     {'tests': {'returncode': False}}, {'tests': {'returncode': 0.0}},
                     {'tests': [0]}, {'returncode': '0'}, {'returncode': 1},
                     {'returncode': False}, {'returncode': 0.0}):
            with self.subTest(data=data):
                self.receipt.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'verification evidence'):
                    gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_symlink_to_passing_verification(self):
        self.receipt.write_text('{"ok": true}', encoding='utf-8')
        link = self.task_dir / 'link.json'
        link.symlink_to(self.receipt)
        with self.assertRaisesRegex(ValueError, 'verification evidence'):
            gate.check_delivery(**self.delivery, verify_evidence=link)

    def test_delivery_cli_accepts_passing_json_and_hints_on_failure(self):
        args = ['gate', 'check-delivery', '--verify-evidence', str(self.receipt)]
        for key, value in self.delivery.items():
            args.extend(['--' + key.replace('_', '-'), str(value)])
        self.receipt.write_text('{"tests": {"returncode": 0}}', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args), 0)
        self.assertTrue(json.loads(output.getvalue())['ok'])
        self.receipt.write_text('{"tests": {"returncode": 1}}', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args), 1)
        result = json.loads(output.getvalue())
        self.assertFalse(result['ok'])
        self.assertIn('verification evidence', result['reason'])
        self.assertIn('--verify-evidence', result['hint'])


class NewFeatureTests(unittest.TestCase):
    LEGACY_TEAM = {"pools": ["A", "B"]}

    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_lock_dry_run_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertFalse(locks.release_lock('A', dry_run=True, locks_dir=path, team=self.LEGACY_TEAM)['would_release'])
            locks.acquire_lock('A', 'owner', 'task', locks_dir=path, team=self.LEGACY_TEAM)
            no_owner = locks.release_lock('A', dry_run=True, locks_dir=path, team=self.LEGACY_TEAM)
            self.assertFalse(no_owner['ok'])
            self.assertFalse(no_owner['would_release'])
            self.assertTrue(no_owner['dry_run'])
            self.assertFalse(locks.release_lock('A', owner='wrong', dry_run=True, locks_dir=path, team=self.LEGACY_TEAM)['ok'])
            self.assertTrue(locks.release_lock('A', owner='wrong', force=True, dry_run=True, locks_dir=path, team=self.LEGACY_TEAM)['would_release'])
            self.assertTrue(locks.release_lock('A', owner='owner', dry_run=True, locks_dir=path, team=self.LEGACY_TEAM)['would_release'])
            self.assertTrue((path / 'A' / 'meta.json').exists())
            with self.assertRaises(ValueError):
                locks.release_lock('invalid', dry_run=True, locks_dir=path, team=self.LEGACY_TEAM)

    def test_release_active_lock_requires_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            locks.acquire_lock('A', 'owner', 'task', locks_dir=path, team=self.LEGACY_TEAM)
            result = locks.release_lock('A', locks_dir=path, team=self.LEGACY_TEAM)
            self.assertFalse(result['ok'])
            self.assertFalse(result['released'])
            self.assertEqual(result['reason'], 'owner is required to release an active lock (or pass --force / --reclaim-stale)')
            self.assertTrue((path / 'A').is_dir())
            self.assertTrue((path / 'A' / 'meta.json').is_file())

    def test_cli_lock_dry_run(self):
        with patch.object(cli.locks, 'release_lock', return_value={'ok': True}) as release, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.lock_main(['release', '--pool', 'A', '--dry-run']), 0)
            self.assertTrue(release.call_args.kwargs['dry_run'])

    def test_gate_error_hints(self):
        pm = config.load_team()['pm']
        pm_reviewer = 'codex' if pm == 'deepseek' else 'deepseek'
        cases = [(['check-role', '--author', 'codex', '--reviewer', 'claude'], 'same-family'),
                 (['check-role', '--author', pm, '--reviewer', pm_reviewer], 'PM author'),
                 (['check-role', '--author', 'missing', '--reviewer', 'deepseek'], 'known members'),
                 (['check-review', '--task-kind', 'image', '--author-family', 'gpt', '--reviewer-family', 'deepseek'], 'Web-first'),
                 (['check-dispatch', '--task-kind', 'image', '--channel', 'local_qwen_image', '--fallback-reason', 'quota_exhausted'], 'ChatGPT Web JSON evidence'),
                 (['check-dispatch', '--task-kind', 'code', '--channel', 'local_cli', '--fallback-reason', 'auth_or_captcha'], 'authentication'),
                 (['check-dispatch', '--task-kind', 'invalid', '--channel', 'local_cli'], 'invalid choice')]
        for args, reason in cases:
            with self.subTest(args=args), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.gate_main(args), 1)
                data = json.loads(output.getvalue())
                self.assertFalse(data['ok'])
                self.assertEqual(data['severity'], 'S2')
                self.assertIn(reason, data['reason'])
                self.assertTrue(data['hint'])


class ScopedDispatchTests(unittest.TestCase):
    def test_options_and_base_separator(self):
        cmd, _ = dispatch.build_cli_command('claude', 'prompt', '/fake', add_dirs=['~/one', Path('/tmp/two')], allowed_tools=['Read', 'Bash(git:*)'])
        self.assertEqual(cmd[-8:], ['--add-dir', str(Path.home() / 'one'), '--add-dir', '/tmp/two', '--allowedTools', 'Read,Bash(git:*)', '--', 'prompt'])
        cmd, _ = dispatch.build_cli_command('claude_adb', 'prompt', '/fake')
        self.assertIn('--allowedTools', cmd)
        self.assertEqual(cmd[-2:], ['--', 'prompt'])
        cmd, _ = dispatch.build_cli_command('claude', 'prompt', '/fake', add_dirs=['/tmp'])
        self.assertEqual(cmd[-4:], ['--add-dir', '/tmp', '--', 'prompt'])

    def test_validation(self):
        for member, kwargs in [('claude_adb', {'allowed_tools': ['Read']}), ('codex_ro', {'add_dirs': ['/tmp']}), ('codex_rw', {'allowed_tools': ['Read']})]:
            with self.subTest(member=member), self.assertRaises(ValueError):
                dispatch.build_cli_command(member, 'p', '/fake', **kwargs)
        for name in ('add_dirs', 'allowed_tools'):
            for value in ('', ' ', '-bad', '  -bad', 'a\nb', 'a\x7fb'):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    dispatch.build_cli_command('claude', 'p', '/fake', **{name: [value]})
            with self.assertRaises(ValueError):
                dispatch.build_cli_command('claude', 'p', '/fake', **{name: 'Read'})
        dispatch.build_cli_command('codex_ro', 'p', '/fake', add_dirs=[], allowed_tools=[])



class DispatchGateIntegrationTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.
        self.quota_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.quota_temp.cleanup)
        patcher = patch.object(dispatch.quota, "COOLDOWN_FILE", Path(self.quota_temp.name) / "quota.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch.object(dispatch.subprocess, "run")
    def test_dispatch_blocks_same_family_and_pm_before_spawn(self, run_mock):
        err_missing_kind = dispatch.dispatch_cli("claude", "hello", reviewer="deepseek")
        self.assertIn("task_kind", err_missing_kind)

        err_missing_reviewer = dispatch.dispatch_cli("codex_rw", "hello", task_kind="code")
        self.assertIn("reviewer", err_missing_reviewer)

        err_same = dispatch.dispatch_cli("codex_rw", "hello", reviewer="claude", task_kind="code")
        self.assertTrue(err_same.startswith("[ERROR]"))
        self.assertIn("same-family", err_same)

        pm = config.load_team()["pm"]
        pm_code_member = "deepseek_rw" if pm == "deepseek" else pm
        pm_research_member = "deepseek_ro" if pm == "deepseek" else pm
        pm_reviewer = "codex" if pm == "deepseek" else "deepseek"

        err_pm = dispatch.dispatch_cli(pm_code_member, "hello", reviewer=pm_reviewer, task_kind="code")
        self.assertTrue(err_pm.startswith("[ERROR]"))
        self.assertIn("PM author", err_pm)

        err_pm_research = dispatch.dispatch_cli(pm_research_member, "hello", task_kind="research")
        self.assertTrue(err_pm_research.startswith("[ERROR]"))
        self.assertIn("PM author", err_pm_research)

        err_web = dispatch.dispatch_cli("codex_rw", "hello", reviewer="deepseek", task_kind="image")
        self.assertTrue(err_web.startswith("[ERROR]"))
        self.assertIn("image fallback requires local_qwen_image", err_web)

        run_mock.assert_not_called()

    def test_dispatch_allows_text_without_web_evidence(self):
        completed = Mock(returncode=0, stdout="ok")
        with patch.object(dispatch, "resolve_bin", return_value="/fake/agy"), patch.object(
            dispatch.subprocess, "run", return_value=completed
        ) as run_mock:
            for kind in ("research", "planning", "writing", "doc_review", "second_opinion"):
                self.assertEqual(dispatch.dispatch_cli("antigravity", "text", reviewer="deepseek", task_kind=kind, terminal=False), "ok")
        self.assertEqual(run_mock.call_count, 5)

    def test_dispatch_allows_valid_role_and_code_kind(self):
        completed = Mock(returncode=0, stdout="ok")
        with patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), patch.object(
            dispatch.subprocess, "run", return_value=completed
        ) as run_mock:
            out = dispatch.dispatch_cli("codex_rw", "implement feature", reviewer="deepseek", task_kind="code", terminal=False)
        self.assertEqual(out, "ok")
        run_mock.assert_called_once()

    def test_pm_custom_fallback_reason_does_not_conflict_with_channel_fallback_enum(self):
        final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "deepseek ok"})
        with tempfile.TemporaryDirectory() as tmp:
            ev = Path(tmp) / "fallback.md"
            ev.write_text("claude 60s timeout", encoding="utf-8")
            with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "claude"}), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
                 patch.object(dispatch.subprocess, "run", side_effect=[
                     Mock(returncode=0, stdout="agy ok"),
                     Mock(returncode=0, stdout=final),
                 ]) as run_mock:
                blocked_self = dispatch.dispatch_cli(
                    "claude", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    terminal=False,
                )
                self.assertIn("PM self-CLI dispatch is blocked", blocked_self)
                cli_out = dispatch.dispatch_cli(
                    "claude", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    allow_self_cli=True,
                    terminal=False,
                )
                deepseek_out = dispatch.dispatch_deepseek(
                    "review task", author="antigravity", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    terminal=False,
                )
                self.assertEqual(cli_out, "agy ok")
                self.assertEqual(deepseek_out, "deepseek ok")
                self.assertEqual(run_mock.call_count, 2)

                bad_channel = dispatch.dispatch_cli(
                    "antigravity", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    channel_fallback_reason="not_a_valid_enum",
                    allow_self_cli=True,
                    terminal=False,
                )
                auth_blocked = dispatch.dispatch_deepseek(
                    "review task", author="codex", task_kind="code",
                    fallback_reason="auth_or_captcha",
                    terminal=False,
                )
                auth_override_cli = dispatch.dispatch_cli(
                    "antigravity", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="auth_or_captcha", channel_fallback_reason="quota_exhausted",
                    terminal=False,
                )
                auth_override_deepseek = dispatch.dispatch_deepseek(
                    "review task", author="codex", task_kind="code",
                    fallback_reason="auth_or_captcha", channel_fallback_reason="quota_exhausted",
                    terminal=False,
                )
                auth_in_channel = dispatch.dispatch_cli(
                    "antigravity", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    channel_fallback_reason="auth_or_captcha",
                    allow_self_cli=True,
                    terminal=False,
                )
                self.assertIn("unknown fallback reason", bad_channel)
                self.assertIn("authentication or captcha", auth_blocked)
                self.assertIn("authentication or captcha", auth_override_cli)
                self.assertIn("authentication or captcha", auth_override_deepseek)
                self.assertIn("authentication or captcha", auth_in_channel)
                self.assertEqual(run_mock.call_count, 2)



class CliTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_real_manage_status_json_entrypoint(self):
        proc = subprocess.run([sys.executable, '-B', str(ROOT / 'manage.py'), 'status', '--json'],
                              cwd=ROOT, capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload['ok'])
        self.assertGreater(payload['member_count'], 0)

    def test_manage_status_and_doctor(self):
        self.assertTrue(cli.status()["ok"])
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "STATE_DIR", Path(tmp)), \
             patch.object(cli, "status", return_value={"databases": {}, "pm": "claude"}), \
             patch("cowork.mcp_server.probe_http_mcp") as probe:
            doc = cli.doctor()
            self.assertIn("python", doc)
            self.assertIn("required_binaries", doc)
            with patch.object(cli.dispatch, "probe_team", return_value={"binaries": {"claude": None, "codex": "/bin/codex", "deepseek": "/bin/deepseek"}}):
                self.assertFalse(cli.doctor()["ok"])
            probe.assert_not_called()

    def test_doctor_http_mcp_health(self):
        binaries = dict.fromkeys(("agy", "claude", "codex", "ds", "deepseek", "ego-browser"), "/bin/test")
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "STATE_DIR", Path(tmp)), \
             patch.object(cli, "status", return_value={"databases": {}, "pm": "claude"}), \
             patch.object(cli.dispatch, "probe_team", return_value={"binaries": binaries}), \
             patch.object(cli.os, "kill") as alive, patch("cowork.mcp_server.probe_http_mcp") as probe:
            path = Path(tmp) / "cowork_http_mcp.pid"
            for raw in (None, "invalid", "0", "-1"):
                if raw is not None:
                    path.write_text(raw)
                doc = cli.doctor()
                self.assertTrue(doc["ok"])
                self.assertEqual(doc["mcp_http"], dict(running=False, pid=None, ok=True, stale=False))
            alive.assert_not_called()
            path.write_text("12345\n")
            alive.side_effect = ProcessLookupError
            self.assertTrue(cli.doctor()["ok"])
            probe.assert_not_called()
            alive.side_effect = None
            probe.return_value = {"ok": True, "runtime": {"stale": False}}
            self.assertTrue(cli.doctor()["ok"])
            probe.assert_called_once_with("http://127.0.0.1:8765/mcp", expected_pid=12345)
            custom = Path(tmp) / 'custom.pid'
            custom.write_text('321')
            with patch.dict(cli.os.environ, COWORK_MCP_HOST='localhost', COWORK_MCP_PORT='9876',
                            COWORK_MCP_PATH='/custom', COWORK_MCP_PID_FILE=str(custom)):
                self.assertTrue(cli.doctor()['ok'])
                probe.assert_called_with('http://localhost:9876/custom', expected_pid=321)
                with patch.dict(binaries, codex=None):
                    self.assertFalse(cli.doctor()['ok'])
            probe.return_value = {"ok": False, "runtime": {"stale": True}, "errors": ["drift"]}
            doc = cli.doctor()
            self.assertFalse(doc["ok"])
            self.assertTrue(doc["mcp_http"]["running"])
            self.assertTrue(doc["mcp_http"]["stale"])
            probe.side_effect = OSError("offline")
            doc = cli.doctor()
            self.assertFalse(doc["ok"])
            self.assertIn("offline", doc["mcp_http"]["errors"][0])

    def test_syntax_audit_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "ROOT", Path(tmp)):
            tools = Path(tmp) / "tools"
            tools.mkdir()
            (tools / "valid.py").write_text("pass")
            target = Path(tmp) / "archived.py"
            target.write_text("def invalid(")
            (tools / "legacy.py").symlink_to(target)
            self.assertEqual(cli.syntax_audit(), {"ok": True, "checked": 1, "errors": []})

    @patch.dict(cli.os.environ, COWORK_ACTIVE_PM='codex')
    def test_runtime_pm_override_in_check_role(self):
        res = gate.check_role("antigravity", "deepseek", pm="codex")
        self.assertTrue(res["ok"])
        self.assertEqual(res["pm"], "codex")
        with self.assertRaisesRegex(ValueError, "PM author"):
            gate.check_role("codex", "deepseek", pm="codex")

        self.assertIn('PM author', dispatch.dispatch_cli('codex_rw', 'test', reviewer='deepseek', task_kind='code'))
        for invalid in ('', 'unknown'):
            with patch.dict(cli.os.environ, COWORK_ACTIVE_PM=invalid), self.assertRaises(ValueError):
                gate.check_role('claude', 'deepseek')

    def test_invalid_team_settings(self):
        from cowork.config import load_team
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'team.json'
            for field, value in [('task_kinds', []), ('task_kinds', {}), ('task_kinds', {'code': [5]}),
                                 ('effort_levels', []), ('effort_levels', ['high', '']), ('default_effort', 'bogus'),
                                 ('members', ['missing']), ('prefix_kinds', ['missing']), ('exempt_prompts', 5)]:
                team = load_team()
                if field == 'task_kinds':
                    team[field] = value
                elif 'effort' in field:
                    team['members']['claude']['cli'][field] = value
                else:
                    prefix = team['dispatch_prompts']['complex_task_prefix']
                    prefix['task_kinds' if field == 'prefix_kinds' else field] = value
                path.write_text(json.dumps(team))
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    load_team(path)

    def test_status_check_doctor_exception_hints(self):
        for cmd, next_step in (('status', 'config/team.json'), ('check', 'unittest'),
                               ('doctor', 'config/deepseek_patches/')):
            with self.subTest(cmd=cmd), patch.object(cli, cmd, side_effect=OSError('cannot read')):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main([cmd, '--json']), 1)
                result = json.loads(output.getvalue())
                self.assertFalse(result['ok'])
                self.assertEqual(result['reason'], 'cannot read')
                self.assertIn(next_step, result['hint'])

    def test_lock_acquire_dry_run_flag_and_help(self):
        run = locks.acquire_lock
        with patch.object(cli.locks, 'acquire_lock') as acquire:
            with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exit_info:
                cli.main(['lock', 'acquire', '--help'])
            self.assertEqual(exit_info.exception.code, 0)
            self.assertIn('--dry-run', output.getvalue())
            acquire.assert_not_called()

            with tempfile.TemporaryDirectory() as tmp:
                locks_dir = Path(tmp) / 'locks'
                legacy_team = {'pools': ['A', 'B']}
                acquire.side_effect = lambda *args, **kwargs: run(*args, **kwargs, locks_dir=locks_dir, team=legacy_team)
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(['lock', 'acquire', '--pool', 'A', '--owner', 'claude',
                                               '--task-id', 'smoke', '--dry-run']), 0)
                self.assertTrue(json.loads(output.getvalue())['would_acquire'])
                self.assertFalse(locks_dir.exists())

    def test_lock_exception_hints(self):
        for args, reason in ((['acquire', '--pool', 'A'], 'required'),
                             (['acquire', '--pool', 'invalid', '--owner', 'claude', '--task-id', 'smoke'],
                              'unknown pool')):
            with self.subTest(args=args), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(['lock', *args]), 1)
                result = json.loads(output.getvalue())
                self.assertFalse(result['ok'])
                self.assertIn(reason, result['reason'])
                self.assertIn('--help', result['hint'])

    def test_lock_conflict_hints(self):
        cases = [('acquire_lock', ['acquire', '--pool', 'A', '--owner', 'deepseek', '--task-id', 'next']),
                 ('release_lock', ['release', '--pool', 'A', '--owner', 'deepseek', '--dry-run'])]
        legacy_team = {'pools': ['A', 'B']}
        with tempfile.TemporaryDirectory() as tmp:
            locks_dir = Path(tmp)
            locks.acquire_lock('A', 'claude', 'first', locks_dir=locks_dir, team=legacy_team)
            for name, args in cases:
                run = getattr(locks, name)
                with self.subTest(name=name), patch.object(locks, name, side_effect=lambda *a, **kw: run(
                        *a, **kw, locks_dir=locks_dir, team=legacy_team)), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(['lock', *args]), 1)
                    result = json.loads(output.getvalue())
                    self.assertFalse(result['ok'])
                    self.assertEqual(result['holder']['owner'], 'claude')
                    self.assertIn('lock status', result['hint'])

    def test_guide_command_json_and_text(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['guide', '--json']), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['guide']['sections'])
        self.assertIn(payload['team']['pm'], payload['team']['members'])
        self.assertIn('claude', payload['team']['members'])
        registry = payload['project_registry']
        self.assertEqual(registry, {'path': None, 'projects': [], 'error': None})
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['guide']), 0)
        text = output.getvalue()
        self.assertIn('成员与可用性', text)
        self.assertIn('项目索引', text)
        self.assertIn('claude', text)

    def test_load_guide_rejects_invalid_shapes(self):
        from cowork.config import load_guide
        good = {'sections': [{'title': '规则', 'items': ['一条规则']}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'guide.json'
            for bad in (
                {'sections': []},
                {'sections': [{'title': '规则', 'items': []}]},
                {**good, 'priority': 'bad'},
                {**good, 'commands': ['ok', 5]},
                {**good, 'team_notes': {'dispatch': 'bad'}},
                {**good, 'projects': {'registry': ''}},
            ):
                path.write_text(json.dumps(bad))
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    load_guide(path)
            path.write_text(json.dumps(good))
            self.assertEqual(load_guide(path), good)

    def test_syntax_audit_passes(self):
        res = cli.syntax_audit()
        self.assertTrue(res["ok"], res["errors"])
        self.assertGreater(res["checked"], 10)



class HardeningTests(unittest.TestCase):
    LEGACY_TEAM = {'pools': ['A', 'B']}

    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_symlink_loop_json_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            loop = Path(tmp) / 'loop'
            loop.symlink_to(loop)
            for entry, args in ((cli.main, ['status', '--json']), (cli.gate_main, ['check-role', '--author', 'claude', '--reviewer', 'deepseek']), (cli.lock_main, ['status'])):
                out = io.StringIO()
                with patch.object(config, 'TEAM_FILE', loop), redirect_stdout(out):
                    self.assertEqual(entry(args), 1)
                self.assertFalse(json.loads(out.getvalue())['ok'])

    def test_stale_reclaim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locks.acquire_lock('A', 'claude', 'task', locks_dir=root, team=self.LEGACY_TEAM)
            self.assertTrue(locks.list_locks(locks_dir=root, team=self.LEGACY_TEAM)['pools']['A']['pid_alive'])
            self.assertFalse(locks.release_lock('A', owner='deepseek', reclaim_stale=True, locks_dir=root, team=self.LEGACY_TEAM)['ok'])
            meta = root / 'A' / 'meta.json'
            data = json.loads(meta.read_text()); data['pid'] = 99999999
            meta.write_text(json.dumps(data))
            with patch.object(locks.os, 'kill', side_effect=ProcessLookupError):
                self.assertTrue(locks.list_locks(locks_dir=root, team=self.LEGACY_TEAM)['pools']['A']['stale'])
                self.assertTrue(locks.release_lock('A', owner='deepseek', reclaim_stale=True, locks_dir=root, team=self.LEGACY_TEAM)['reclaimed_stale'])
            self.assertIsNone(locks._is_pid_alive(True))

    def test_reclaim_serializes_concurrent_acquire(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(locks.acquire_lock('A', 'old', 'old', locks_dir=root, team=self.LEGACY_TEAM)['ok'])
            entered, resume, attempting = threading.Event(), threading.Event(), threading.Event()
            results = {}
            def stale(_pid):
                entered.set()
                if not resume.wait(2):
                    raise RuntimeError('test timed out')
                return False
            def reclaim():
                results['release'] = locks.release_lock('A', reclaim_stale=True, locks_dir=root, team=self.LEGACY_TEAM)
            def acquire():
                results['acquire'] = locks.acquire_lock('A', 'new', 'new', locks_dir=root, team=self.LEGACY_TEAM)
            real_flock = locks.fcntl.flock
            def observed_flock(fd, operation):
                if threading.current_thread().name == 'concurrent-acquire' and operation == locks.fcntl.LOCK_EX:
                    attempting.set()
                return real_flock(fd, operation)
            with patch.object(locks, '_is_pid_alive', side_effect=stale), \
                 patch.object(locks.fcntl, 'flock', side_effect=observed_flock):
                first = threading.Thread(target=reclaim)
                second = threading.Thread(target=acquire, name='concurrent-acquire')
                first.start()
                try:
                    self.assertTrue(entered.wait(2))
                    second.start()
                    self.assertTrue(attempting.wait(2))
                finally:
                    resume.set()
                    first.join(2)
                    if second.ident is not None:
                        second.join(2)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertTrue(results['release']['reclaimed_stale'])
            self.assertTrue(results['acquire']['ok'])
            self.assertEqual(json.loads((root / 'A' / 'meta.json').read_text())['owner'], 'new')

    def test_lock_symlink_and_failed_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            external = root / 'external'
            external.mkdir()
            (external / 'meta.json').write_text('keep')
            (root / 'A').symlink_to(external, target_is_directory=True)
            self.assertFalse(locks.release_lock('A', force=True, locks_dir=root, team=self.LEGACY_TEAM)['ok'])
            self.assertEqual((external / 'meta.json').read_text(), 'keep')
            (root / 'A').unlink()
            with patch.object(Path, 'write_text', side_effect=OSError('write failed')):
                result = locks.acquire_lock('A', 'owner', 'task', locks_dir=root, team=self.LEGACY_TEAM)
            self.assertFalse(result['ok'])
            self.assertFalse((root / 'A').exists())

    def test_fingerprint_evidence_changed_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('brief.md', 'thread.md', 'author', 'review'):
                (root / name).write_text(name)
            tracked = root / 'tracked'; tracked.write_text('one')
            (root / 'src').mkdir()
            untracked_src = root / 'src' / 'new_mod.py'; untracked_src.write_text('v1')
            def fake_git(args, **kwargs):
                self.assertIn('--porcelain=v2', args)
                self.assertIn('-z', args)
                self.assertEqual(kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
                tracked_path = b'tracked' if tracked.read_text() == 'one' else b'tracked changed'
                return (b'# branch.oid ' + b'a' * 40 + b'\0'
                        + b'1 .M N... 100644 100644 100644 ' + b'b' * 40 + b' ' + b'b' * 40 + b' ' + tracked_path + b'\0'
                        + b'u UU N... 100644 100644 100644 100644 ' + b'd' * 40 + b' ' + b'e' * 40 + b' ' + b'f' * 40 + b' conflict\0'
                        + b'2 R. N... 100644 100644 100644 ' + b'c' * 40 + b' ' + b'c' * 40 + b' R100 renamed\0old-name\0'
                        + b'? src/new_mod.py\0'
                        + b'? tasks/demo/verify.json\0')
            with patch.object(cli.subprocess, 'check_output', side_effect=fake_git):
                first = cli.workspace_fingerprint(root)
                self.assertEqual(first['git_head'], 'a' * 40)
                self.assertEqual(first['dirty_files'], 5)
                untracked_src.write_text('v2')
                self.assertNotEqual(cli.workspace_fingerprint(root)['dirty_sha256'], first['dirty_sha256'])
                untracked_src.write_text('v1')
                evidence = root / 'verify.json'
                evidence.write_text(json.dumps({'ok': True, 'workspace_fingerprint': first}))
                real = cli.workspace_fingerprint
                with patch.object(cli, 'workspace_fingerprint', side_effect=lambda: real(root)):
                    kwargs = dict(task_dir=root, task_kind='code', author='codex', reviewer='deepseek', author_log=root/'author', review_file=root/'review', verify_evidence=evidence, require_matching_fingerprint=True)
                    self.assertTrue(gate.check_delivery(**kwargs)['ok'])
                    tracked.write_text('two')
                    with self.assertRaisesRegex(ValueError, 'verification evidence'):
                        gate.check_delivery(**kwargs)
                    evidence.write_text('{"ok": true}')
                    with self.assertRaisesRegex(ValueError, 'verification evidence'):
                        gate.check_delivery(**kwargs)


if __name__ == "__main__":
    unittest.main()
