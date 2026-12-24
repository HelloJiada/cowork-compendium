import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cowork import budget, cli, config, dispatch, gate, sessions
from tests._helpers import patch_unpaused_team


class DynamicPMTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, COWORK_SESSIONS_FILE=str(self.root / 'bindings.json')))
        self.enterContext(patch.object(budget, 'LEDGER_FILE', self.root / 'ledger.jsonl'))
        os.environ.pop('COWORK_ACTIVE_PM', None)
        self.active = self.enterContext(patch.object(sessions, 'get_active_main', return_value=None))
        self.enterContext(patch.object(sessions, 'set_active_main', side_effect=AssertionError))
        self.enterContext(patch.object(cli.quota, 'list_cooldowns', return_value={'active': {}}))

    def test_status_role_dispatch(self):
        team = config.load_team()
        direct_map = team['policies'].get('pm_direct_author_by_main_cli', {})
        self.assertEqual(direct_map, {})
        # No static fallback PM: without an active session, status reports pm=None and gates fail closed.
        self.assertIsNone(cli.status()['pm'])
        with self.assertRaisesRegex(ValueError, '未声明当前主会话 PM'):
            gate.check_role('deepseek', 'codex')
        for entry, pm in (('claude', 'claude'), ('agy', 'agy_worker'), ('antigravity', 'antigravity'),
                          ('codex', 'codex'), ('deepseek', 'deepseek'), ('gemini.app', 'gemini_pi'),
                          ('pi', 'gemini_pi')):
            with self.subTest(entry=entry):
                self.active.return_value = (entry, 'test')
                st = cli.status()
                self.assertEqual(st['pm'], pm)
                self.assertFalse(st['pm_direct_author_enabled'])
                role_author, role_reviewer = ('codex', 'agy_worker') if pm == 'deepseek' else ('deepseek', 'codex')
                self.assertEqual(gate.check_role(role_author, role_reviewer)['pm'], pm)
                # PM strictly cannot author without explicit fallback reason + evidence
                with self.assertRaisesRegex(ValueError, 'PM author'):
                    gate.check_role(pm, 'codex' if pm == 'deepseek' else 'deepseek')
                if pm != 'antigravity':
                    member = 'codex_ro' if pm == 'codex' else ('deepseek_ro' if pm == 'deepseek' else ('agy_ro' if pm == 'agy_worker' else pm))
                    with self.assertRaisesRegex(ValueError, 'PM author|self-CLI'):
                        dispatch.validate_cli_dispatch(member, 'test', task_kind='research')
        # Unknown main_cli also does not silently fall back to any static PM
        self.active.return_value = ('unknown', 'test')
        self.assertIsNone(cli.status()['pm'])

    def test_direct_delivery_still_requires_independent_review(self):
        for name in ('brief.md', 'log', 'review'):
            (self.root / name).write_text('verified')
        self.active.return_value = ('codex', 'old')
        for entry, expected_pm in (
            ('gemini.app', 'gemini_pi'),
            ('pi', 'gemini_pi'),
            ('agy', 'agy_worker'),
            ('antigravity', 'antigravity'),
        ):
            args = dict(main_cli=entry, main_session_id='new')
            st = cli.status(**args)
            self.assertEqual(st['pm'], expected_pm)
            self.assertFalse(st['pm_direct_author_enabled'])
            # Without fallback reason + evidence, PM direct delivery MUST be blocked
            with self.assertRaisesRegex(ValueError, 'PM author'):
                gate.check_delivery(self.root, expected_pm, 'grok_ro', self.root / 'log',
                                    self.root / 'review', 'code', **args)
            # With explicit emergency fallback reason + evidence + cross-family review, delivery passes
            self.assertTrue(gate.check_delivery(
                self.root, expected_pm, 'grok_ro', self.root / 'log',
                self.root / 'review', 'code',
                fallback_reason='all_workers_unavailable', fallback_evidence=self.root / 'log',
                **args,
            )['ok'])
            for reviewer in ('antigravity', 'gemini_pi', 'agy_worker'):
                with self.assertRaises(ValueError):
                    gate.check_role(
                        expected_pm, reviewer,
                        fallback_reason='all_workers_unavailable', fallback_evidence=self.root / 'log',
                        **args,
                    )
            if expected_pm == 'gemini_pi':
                with self.assertRaisesRegex(ValueError, 'self-CLI'):
                    dispatch.validate_cli_dispatch('gemini_pi', 'test', task_kind='code', reviewer='deepseek',
                        allow_self_cli=True, fallback_reason='test', fallback_evidence=self.root / 'log', **args)
            elif expected_pm == 'agy_worker':
                with self.assertRaisesRegex(ValueError, 'self-CLI'):
                    dispatch.validate_cli_dispatch('agy_rw', 'test', task_kind='code', reviewer='grok',
                        fallback_reason='test', fallback_evidence=self.root / 'log', **args)
            dispatch.validate_cli_dispatch('codex_ro', 'test', task_kind='research', task_profile="research", **args)
        self.active.assert_not_called()

    def test_override_cannot_transfer_exception(self):
        self.active.return_value = ('pi', 'old')
        os.environ['COWORK_ACTIVE_PM'] = 'gemini_pi'
        with self.assertRaisesRegex(ValueError, 'PM author'):
            gate.check_role('gemini_pi', 'deepseek', main_cli='claude', main_session_id='new')
        os.environ['COWORK_ACTIVE_PM'] = 'codex'
        self.assertEqual(cli.status()['pm'], 'codex')
        with self.assertRaisesRegex(ValueError, 'PM author'):
            gate.check_role('codex', 'deepseek')
        with self.assertRaises(ValueError):
            gate.check_role('codex', 'deepseek', main_cli='pi')

    def test_candidates(self):
        self.active.return_value = ('pi', 'test')
        team = config.load_team()
        candidates = team['review_candidates']
        self.assertCountEqual(candidates, ['codex', 'deepseek', 'aws_quick', 'grok', 'doubao', 'codebuddy', 'claude', 'agy_worker'])
        ev = self.root / 'ev.md'
        ev.write_text('verified')
        for reviewer in candidates:
            if team['members'][reviewer].get('paused') is True:
                with self.assertRaisesRegex(ValueError, 'is paused'):
                    gate.check_role('gemini_pi', reviewer, fallback_reason='test', fallback_evidence=ev)
            elif reviewer == 'agy_worker':
                with self.assertRaisesRegex(ValueError, 'same-family'):
                    gate.check_role('gemini_pi', reviewer, fallback_reason='test', fallback_evidence=ev)
            else:
                self.assertTrue(gate.check_role('gemini_pi', reviewer, fallback_reason='test', fallback_evidence=ev)['ok'])

    def test_routing(self):
        routes = config.load_team()['channel_routing']
        self.assertEqual(routes['research'], ['gemini_pi', 'agy_ro', 'codex_ro', 'aws_quick', 'doubao_ro', 'grok_ro', 'codebuddy_ro', 'deepseek_ro'])
        self.assertEqual(routes['planning'], ['agy_ro', 'codex_ro', 'aws_quick', 'gemini_pi', 'doubao_ro', 'grok_ro', 'deepseek_ro'])
        self.assertEqual(routes['code'], ['agy_rw', 'codex_rw', 'gemini_pi', 'doubao_rw', 'grok_rw', 'deepseek_rw', 'codebuddy_rw'])
        self.assertEqual(routes['script'], ['codebuddy_rw', 'agy_rw', 'codex_rw', 'doubao_rw', 'gemini_pi', 'grok_rw', 'deepseek_rw'])
        self.assertEqual(routes['writing'], ['gemini_pi', 'agy_ro', 'aws_quick', 'doubao_ro', 'codex_ro', 'grok_ro', 'codebuddy_ro'])
        self.assertEqual(routes['novel_writing'], ['gemini_pi', 'agy_ro', 'doubao_ro', 'aws_quick', 'grok_ro'])
        for kind in ('doc_review', 'second_opinion'):
            self.assertEqual(routes[kind], ['codex_ro', 'agy_ro', 'aws_quick', 'doubao_ro', 'grok_ro', 'deepseek_ro'])

    def test_paused_pm_fallback_and_env_override_error(self):
        team = config.load_team()
        team['members']['claude']['paused'] = True
        team['members']['antigravity']['paused'] = True

        # Fail-closed: paused mapped PM never silently falls back to another static member
        with self.assertRaisesRegex(ValueError, 'is paused'):
            config.resolve_active_pm(team, main_cli='claude')
        with self.assertRaisesRegex(ValueError, 'is paused'):
            config.resolve_active_pm(team, main_cli='antigravity')
        self.assertIsNone(config.resolve_active_pm(team, main_cli='claude', required=False))
        self.assertIsNone(config.resolve_active_pm(team, main_cli='unknown', required=False))
        self.assertEqual(config.resolve_active_pm(team, main_cli='agy'), 'agy_worker')
        self.assertEqual(config.resolve_active_pm(team, main_cli='pi'), 'gemini_pi')

        # Explicit COWORK_ACTIVE_PM pointing to a paused member raises ValueError on required=True,
        # and cleanly returns None on read-only required=False
        with patch.dict(os.environ, COWORK_ACTIVE_PM='claude'):
            with self.assertRaisesRegex(ValueError, 'is paused'):
                config.resolve_active_pm(team, main_cli='codex')
            self.assertIsNone(config.resolve_active_pm(team, main_cli='codex', required=False))

        # Unknown entry with required=True fails closed
        with self.assertRaisesRegex(ValueError, '未声明当前主会话 PM'):
            config.resolve_active_pm(team, main_cli='unknown')

    def test_worker_models_and_resume(self):
        for worker, light, heavy in (
            ('agy_rw', 'gemini-2.5-flash-medium', 'gemini-2.5-flash-medium'),
            ('claude', 'gpt-5', 'gpt-5'),
            ('codex_ro', 'gpt-5', 'gpt-5'),
            ('codex_rw', 'gpt-5', 'gpt-5'),
            ('gemini_pi', 'gemini-pro', 'gemini-pro'),
        ):
            with self.subTest(worker=worker):
                entry = 'codex' if worker == 'claude' else 'claude'
                team, specs, command, meta = dispatch.validate_cli_dispatch(worker, 'test', task_kind='research', task_profile="research",
                    main_cli=entry, main_session_id='test', task_id='task-test')
                self.assertIn(light, command)
                self.assertEqual(meta['model'], light)
                protocol = sessions.protocol_for(specs[worker])
                session = dict(protocol=protocol, resume_session_id='aabbccdd-1234-4321-8123-123456789012',
                               output_file=str(self.root / 'out'))
                cmd, info = dispatch.build_cli_command(worker, 'test', '/fake', task_kind='code',
                    team=team, _specs=specs, session=session)
                self.assertIn(heavy, cmd)
                self.assertIn('auto:research', info['effort'])
                with self.assertRaisesRegex(ValueError, 'task_profile'):
                    dispatch.build_cli_command(worker, 'test', '/fake', task_kind='code', team=team,
                        _specs=specs, session=session, model=light)
                with self.assertRaises(ValueError):
                    dispatch.build_cli_command(worker, 'test', '/fake', task_profile="development", model='not-listed')
