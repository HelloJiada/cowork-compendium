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
        default_pm = team['pm']
        direct_map = team['policies'].get('pm_direct_author_by_main_cli', {})
        self.assertEqual(cli.status()['pm'], default_pm)
        for entry, pm in (('claude', 'claude'), ('agy', 'antigravity'), ('antigravity', 'antigravity'),
                          ('codex', 'codex'), ('deepseek', 'deepseek'), ('gemini.app', 'xiaolongbao'),
                          ('pi', 'xiaolongbao'), ('unknown', default_pm)):
            with self.subTest(entry=entry):
                self.active.return_value = (entry, 'test')
                st = cli.status()
                self.assertEqual(st['pm'], pm)
                self.assertEqual(st['pm_direct_author_enabled'], direct_map.get(entry) == pm)
                role_author, role_reviewer = ('codex', 'antigravity') if pm == 'deepseek' else ('deepseek', 'codex')
                self.assertEqual(gate.check_role(role_author, role_reviewer)['pm'], pm)
                if direct_map.get(entry) != pm:
                    with self.assertRaisesRegex(ValueError, 'PM author'):
                        gate.check_role(pm, 'codex' if pm == 'deepseek' else 'deepseek')
                else:
                    self.assertTrue(gate.check_role(pm, 'grok')['ok'])
                member = 'codex_ro' if pm == 'codex' else ('deepseek_ro' if pm == 'deepseek' else pm)
                with self.assertRaisesRegex(ValueError, 'PM author|self-CLI'):
                    dispatch.validate_cli_dispatch(member, 'test', task_kind='research')

    def test_direct_delivery_still_requires_independent_review(self):
        for name in ('brief.md', 'log', 'review'):
            (self.root / name).write_text('verified')
        self.active.return_value = ('codex', 'old')
        for entry, expected_pm in (
            ('gemini.app', 'xiaolongbao'),
            ('pi', 'xiaolongbao'),
            ('agy', 'antigravity'),
            ('antigravity', 'antigravity'),
        ):
            args = dict(main_cli=entry, main_session_id='new')
            st = cli.status(**args)
            self.assertEqual(st['pm'], expected_pm)
            self.assertTrue(st['pm_direct_author_enabled'])
            self.assertTrue(gate.check_delivery(self.root, expected_pm, 'grok_ro', self.root / 'log',
                                                self.root / 'review', 'code', **args)['ok'])
            for reviewer in ('antigravity', 'xiaolongbao'):
                with self.assertRaises(ValueError):
                    gate.check_role(expected_pm, reviewer, **args)
            if expected_pm == 'xiaolongbao':
                with self.assertRaisesRegex(ValueError, 'self-CLI'):
                    dispatch.validate_cli_dispatch('xiaolongbao', 'test', task_kind='code', reviewer='deepseek',
                        allow_self_cli=True, fallback_reason='test', fallback_evidence=self.root / 'log', **args)
            else:
                with self.assertRaisesRegex(ValueError, 'self-CLI'):
                    dispatch.validate_cli_dispatch('antigravity', 'test', task_kind='code', reviewer='grok',
                        fallback_reason='test', fallback_evidence=self.root / 'log', **args)
            dispatch.validate_cli_dispatch('codex_ro', 'test', task_kind='research', task_profile="research", **args)
        self.active.assert_not_called()

    def test_override_cannot_transfer_exception(self):
        self.active.return_value = ('pi', 'old')
        os.environ['COWORK_ACTIVE_PM'] = 'xiaolongbao'
        with self.assertRaisesRegex(ValueError, 'PM author'):
            gate.check_role('xiaolongbao', 'deepseek', main_cli='claude', main_session_id='new')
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
        self.assertCountEqual(candidates, ['codex', 'deepseek', 'xiaohanbao', 'grok', 'doubao', 'codebuddy', 'claude', 'antigravity'])
        for reviewer in candidates:
            if team['members'][reviewer].get('paused') is True:
                with self.assertRaisesRegex(ValueError, 'is paused'):
                    gate.check_role('xiaolongbao', reviewer)
            elif reviewer == 'antigravity':
                with self.assertRaisesRegex(ValueError, 'same-family'):
                    gate.check_role('xiaolongbao', reviewer)
            else:
                self.assertTrue(gate.check_role('xiaolongbao', reviewer)['ok'])

    def test_routing(self):
        routes = config.load_team()['channel_routing']
        self.assertEqual(routes['research'], ['xiaolongbao', 'xiaohanbao', 'doubao_ro', 'grok_ro', 'codebuddy_ro', 'deepseek_ro'])
        self.assertEqual(routes['planning'], ['xiaolongbao', 'xiaohanbao', 'doubao_ro', 'grok_ro', 'deepseek_ro'])
        self.assertEqual(routes['code'], ['xiaolongbao', 'doubao_rw', 'grok_rw', 'deepseek_rw', 'codebuddy_rw'])
        self.assertEqual(routes['script'], ['codebuddy_rw', 'doubao_rw', 'xiaolongbao', 'grok_rw', 'deepseek_rw'])
        self.assertEqual(routes['writing'], ['xiaolongbao', 'xiaohanbao', 'doubao_ro', 'grok_ro', 'codebuddy_ro'])
        self.assertEqual(routes['novel_writing'], ['xiaolongbao', 'xiaohanbao', 'doubao_ro', 'grok_ro'])
        for kind in ('doc_review', 'second_opinion'):
            self.assertEqual(routes[kind], ['xiaohanbao', 'doubao_ro', 'grok_ro', 'deepseek_ro', 'codex_ro'])

    def test_paused_pm_fallback_and_env_override_error(self):
        team = config.load_team()
        team['pm'] = 'codex'
        team['members']['claude']['paused'] = True
        team['members']['antigravity']['paused'] = True

        # pm_by_main_cli mapped to a paused member skips mapping and falls back to team['pm']
        self.assertEqual(config.resolve_active_pm(team, main_cli='claude'), 'codex')
        self.assertEqual(config.resolve_active_pm(team, main_cli='agy'), 'codex')
        self.assertEqual(config.resolve_active_pm(team, main_cli='pi'), 'xiaolongbao')

        # Explicit COWORK_ACTIVE_PM pointing to a paused member raises ValueError
        with patch.dict(os.environ, COWORK_ACTIVE_PM='claude'):
            with self.assertRaisesRegex(ValueError, 'is paused'):
                config.resolve_active_pm(team, main_cli='codex')

        # If default team['pm'] is also paused, fallback raises ValueError
        team['members']['codex']['paused'] = True
        with self.assertRaisesRegex(ValueError, 'is paused'):
            config.resolve_active_pm(team, main_cli='claude')
        with self.assertRaisesRegex(ValueError, 'is paused'):
            config.resolve_active_pm(team, main_cli='unknown')

    def test_worker_models_and_resume(self):
        for worker, light, heavy in (
            ('antigravity', 'gemini-2.5-flash-medium', 'gemini-2.5-flash-medium'),
            ('claude', 'gpt-5', 'gpt-5'),
            ('codex_ro', 'gpt-5', 'gpt-5'),
            ('codex_rw', 'gpt-5', 'gpt-5'),
            ('xiaolongbao', 'gemini-pro', 'gemini-pro'),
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
