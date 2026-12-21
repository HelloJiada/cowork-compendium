import asyncio
import inspect
import json
import importlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import config, dispatch
from tests._helpers import patch_unpaused_team


def _sandbox_process_info(test, reviews):
    """Only fake ps metadata when sandboxed. Keep real child reaping and liveness checks."""
    try:
        reviews._ps(reviews.os.getpid(), "lstart=")
    except PermissionError:
        def metadata(pid, fields):
            try:
                reviews.os.kill(pid, 0)
            except ProcessLookupError:
                return ""
            return ("S " if fields == "stat=,lstart=" else "") + f"test-start-{pid}"

        probe = patch.object(reviews, "_ps", side_effect=metadata)
        probe.start()
        test.addCleanup(probe.stop)


def _load_mcp(test):
    try:
        return importlib.import_module('cowork.mcp_server')
    except ImportError:
        test.skipTest('MCP package unavailable')


class DispatchTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.
        self.quota_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.quota_temp.cleanup)
        patcher = patch.object(dispatch.quota, "COOLDOWN_FILE", Path(self.quota_temp.name) / "quota.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_claude_defaults_and_combinations(self):
        team = config.load_team()
        cfg = team['members']['claude']['cli']
        self.assertTrue(cfg['dynamic_model'])
        self.assertTrue(cfg['dynamic_effort'])
        self.assertEqual(cfg['default_model'], 'gpt-5')
        self.assertEqual(cfg['effort_levels'], ['low', 'medium', 'high', 'xhigh', 'max'])
        for member in ('claude', 'claude_adb'):
            defaults, metadata = dispatch.build_cli_command(member, 'prompt', '/fake')
            self.assertEqual(defaults[-1], 'prompt')
            self.assertIn('--model', defaults)
            self.assertIn('gpt-5', defaults)
            self.assertIn('--effort', defaults)
            self.assertIn('medium', defaults)
            self.assertEqual(metadata['model'], 'gpt-5')
            self.assertEqual(metadata['effort'], 'default (medium)')
            for effort in cfg['worker_effort_levels']:
                with self.subTest(member=member, effort=effort):
                    command, meta = dispatch.build_cli_command(member, 'prompt', '/fake', effort=effort)
                    self.assertIn('gpt-5', command)
                    self.assertIn(effort, command)
                    self.assertEqual(meta['model'], 'gpt-5')
                    self.assertEqual(meta['effort'], effort)
            for kwargs in ({'model': 'sonnet'}, {'model': 'gpt-5-pro[2M]'}, {'effort': 'invalid'}):
                with self.subTest(member=member, kwargs=kwargs), self.assertRaises(ValueError):
                    dispatch.build_cli_command(member, 'prompt', '/fake', **kwargs)

    def test_claude_worker_routes(self):
        cli = config.load_team()['members']['claude']['cli']
        self.assertEqual(len(cli['task_profiles']), 24)
        for member in ('claude', 'claude_adb'):
            def build(**kw):
                return dispatch.build_cli_command(member, 'task', '/fake', **kw)[0]
            for key, profile in cli['task_profiles'].items():
                if key != 'local':
                    with self.subTest(member=member, key=key):
                        cmd = build(task_profile=key)
                        self.assertEqual(cmd[cmd.index('--model') + 1], profile['model'])
                        self.assertEqual(cmd[cmd.index('--effort') + 1], profile['effort'])
                        self.assertNotIn('[1M]', profile['model'])
            for model in cli['allowed_models']:
                for effort in cli['worker_effort_levels']:
                    cmd = build(model=model, effort=effort, task_profile='design')
                    self.assertIn(model, cmd)
                    self.assertIn(effort, cmd)
            self.assertIn('low', build(task_profile='copy', model='gpt-5-pro'))
            self.assertIn('gpt-5-vision', build(task_profile='design', effort='low'))
            self.assertIn('low', build(task_profile='organize', same_hypothesis_failures=1))
            self.assertIn('medium', build(task_profile='organize', same_hypothesis_failures=1,
                                        reasoning_insufficient=True))
            self.assertIn('high', build(task_profile='decision', reasoning_insufficient=True, same_hypothesis_failures=1))
            self.assertIn('high', build(task_profile='copy', difficulty='medium', risk='xhigh'))
            for bad in (dict(task_kind='deterministic'), dict(task_profile='local'), dict(task_profile='bad'),
                        dict(same_hypothesis_failures=2, effort='max'), dict(difficulty='bad'), dict(risk='bad'),
                        dict(task_profile='copy', long_context=True), dict(same_hypothesis_failures=-1)):
                with self.assertRaises(ValueError):
                    build(**bad)

    def test_worker_budget_and_capabilities(self):
        team = config.load_team()
        for member in ('claude', 'claude_adb', 'codex_ro', 'codex_rw', 'antigravity', 'xiaolongbao', 'deepseek'):
            cli = team['members'][config.resolve_member_id(member, team)]['cli']
            def build(**kw):
                if member == 'deepseek':
                    return dispatch.build_deepseek_command('/fake', team=team, **kw)
                return dispatch.build_cli_command(member, 'task', '/fake', team=team, **kw)
            for profile, row in cli['task_profiles'].items():
                with self.subTest(member=member, profile=profile):
                    if profile == 'local':
                        with self.assertRaises(ValueError):
                            build(task_profile=profile)
                        continue
                    cmd, meta = build(task_profile=profile)
                    self.assertEqual(meta['model'], row['model'])
                    if row['model'] == 'gemini-flash':
                        self.assertNotIn('--thinking', cmd)
                    else:
                        self.assertEqual(meta['effort'].split()[0], row['effort'])
                    if member == 'antigravity':
                        self.assertNotIn('--effort', cmd)
                    if row['model'] == 'gemini-flash':
                        with self.assertRaisesRegex(ValueError, '非推理模型'):
                            build(task_profile=profile, difficulty='max', risk='xhigh',
                                  reasoning_insufficient=True, same_hypothesis_failures=1)
                        continue
                    _, upgraded = build(task_profile=profile, difficulty='max', risk='xhigh',
                                        reasoning_insufficient=True, same_hypothesis_failures=1)
                    self.assertNotIn(upgraded['effort'].split()[0], ('xhigh', 'max'))
            for effort in ('XHIGH', ' max '):
                with self.assertRaisesRegex(ValueError, '主会话'):
                    build(effort=effort)
            with self.assertRaisesRegex(ValueError, '同一假设'):
                build(same_hypothesis_failures=2)

    def test_claude_profile_resume(self):
        for member in ('claude', 'claude_adb'):
            team, specs, cmd, meta = dispatch.validate_cli_dispatch(
                member, 'task', main_cli='codex', main_session_id='worker-test', task_kind='research',
                task_profile='design', long_context=True, reasoning_insufficient=True, same_hypothesis_failures=1)
            self.assertIn('gpt-5-vision[1M]', cmd)
            self.assertIn('high', cmd)
            resumed, info = dispatch.build_cli_command(member, 'task', '/fake', team=team, _specs=specs,
                task_kind='research', session=dict(protocol='claude', resume_session_id='abc'))
            self.assertIn('--resume', resumed)
            self.assertEqual(info, meta)

    def test_codex_dynamic_model_and_effort(self):
        team = config.load_team()
        cfg = team['members']['codex']['cli']
        self.assertTrue(cfg['dynamic_model'])
        self.assertTrue(cfg['dynamic_effort'])
        self.assertEqual(cfg['default_model'], 'gpt-5')
        self.assertEqual(cfg['effort_levels'], ['low', 'medium', 'high', 'xhigh', 'max'])
        for member in ('codex_ro', 'codex_rw'):
            command, metadata = dispatch.build_cli_command(member, 'prompt', '/fake')
            self.assertEqual(command[-5:], ['-m', 'gpt-5', '-c', 'model_reasoning_effort="medium"', 'prompt'])
            self.assertEqual(command[1:5], ['exec', '--skip-git-repo-check', '--sandbox', 'read-only' if member == 'codex_ro' else 'workspace-write'])
            self.assertEqual(metadata['model'], 'gpt-5')
            self.assertEqual(metadata['effort'], 'default (medium)')
            for effort in cfg['worker_effort_levels']:
                command, meta = dispatch.build_cli_command(member, 'prompt', '/fake', effort=effort)
                self.assertEqual(command[-5:], ['-m', 'gpt-5', '-c', f'model_reasoning_effort="{effort}"', 'prompt'])
                self.assertEqual(meta['effort'], effort)
            for kwargs in ({'model': 'unknown-model'}, {'model': 'gpt-5-pro[1M]'}, {'effort': 'invalid'}):
                with self.assertRaises(ValueError):
                    dispatch.build_cli_command(member, 'prompt', '/fake', **kwargs)

    def test_deepseek_gates(self):
        final = json.dumps({'type': 'final', 'reason': {'kind': 'completed'}, 'text': 'ok'})
        with patch.object(dispatch, 'resolve_bin', return_value='/fake'), patch.object(dispatch.subprocess, 'run', return_value=Mock(returncode=0, stdout=final)) as run:
            self.assertIn('task_kind', dispatch.dispatch_deepseek('task'))
            self.assertIn('[ERROR]', dispatch.dispatch_deepseek('task', author='deepseek', task_kind='code'))
            self.assertIn('[ERROR]', dispatch.dispatch_deepseek('task', task_kind='image'))
            run.assert_not_called()
            self.assertEqual(dispatch.dispatch_deepseek('task', author='codex', task_kind='code', terminal=False), 'ok')
            self.assertEqual(dispatch.dispatch_deepseek('task', author='codex', task_kind='research', terminal=False), 'ok')
            self.assertEqual(run.call_count, 2)

    def test_invalid_no_process_or_logs(self):
        with patch.object(dispatch, 'resolve_bin') as resolve, patch.object(dispatch.subprocess, 'run') as run:
            for member, kwargs in (('claude', {'model': 'missing'}), ('claude', {'effort': 'missing'}),
                                   ('unknown', {})):
                with self.subTest(member=member, kwargs=kwargs):
                    self.assertIn('[ERROR]', dispatch.dispatch_cli(member, 'task', **kwargs))
            resolve.assert_not_called()
            run.assert_not_called()

    def test_invalid_prompts_rejected_before_process_or_logs(self):
        with patch.object(dispatch, 'resolve_bin') as resolve, patch.object(dispatch.subprocess, 'run') as run:
            for member in ('claude', 'claude_adb', 'codex_ro', 'codex_rw', 'antigravity'):
                for prompt in ('', ' \t ', None, 42, '-flag', '  -flag'):
                    with self.subTest(member=member, prompt=prompt):
                        self.assertIn('[ERROR]', dispatch.dispatch_cli(member, prompt))
            resolve.assert_not_called()
            run.assert_not_called()

    def test_sync_stdin_is_devnull(self):
        team = config.load_team()
        team['pm'] = 'codex'  # Exercise Claude as a worker without binding a main session.
        self.enterContext(patch.object(dispatch, 'load_team', return_value=team))
        with patch.object(dispatch, 'resolve_bin', return_value='/fake/claude'), \
             patch.object(dispatch.subprocess, 'run', return_value=Mock(returncode=0, stdout='ok')) as run:
            self.assertEqual(dispatch.dispatch_cli('claude', 'task', reviewer='deepseek', task_kind='code', terminal=False), 'ok')
        self.assertIs(run.call_args.kwargs['stdin'], dispatch.subprocess.DEVNULL)

    def test_static_patches(self):
        for level in ('off', 'low', 'high', 'max'):
            patch_path = config.DEEPSEEK_PATCH_DIR / f'{level}.yml'
            text = patch_path.read_text(encoding='utf-8')
            self.assertEqual(text, f'- id: agent-default-model\n  config:\n    provider: deepseek-official\n    model: deepseek-reasoner\n    reasoningEffort: {level}\n')

    def test_effort_by_task_kind(self):
        standard = dict(script='low', research='medium', writing='medium', doc_review='medium',
                        code='medium', planning='medium', second_opinion='medium')
        expected_matrix = dict(claude=standard, codex_ro=standard, codex_rw=standard,
                               deepseek={k: 'high' if k == 'planning' else 'low' for k in standard})
        for member, routes in expected_matrix.items():
            for kind, level in routes.items():
                with self.subTest(member=member, kind=kind):
                    if member == 'deepseek':
                        cmd, meta = dispatch.build_deepseek_command('/fake', task_kind=kind)
                        self.assertEqual(Path(cmd[cmd.index('--patch') + 1]).name, f'{level}.yml')
                    else:
                        cmd, meta = dispatch.build_cli_command(member, 'task', '/fake', task_kind=kind)
                        if member == 'claude':
                            self.assertEqual(cmd[cmd.index('--effort') + 1], level)
                        else:
                            self.assertIn(f'model_reasoning_effort="{level}"', cmd)
                    self.assertEqual(meta['effort'], f'{level} (auto:{kind})')

    def test_effort_override_and_unmapped_fallback(self):
        for member in ('claude', 'codex_rw'):
            for effort in (' MAX ', 'xhigh'):
                with self.assertRaisesRegex(ValueError, '主会话'):
                    dispatch.build_cli_command(member, 'task', '/fake', effort=effort, task_kind='script')
            _, meta = dispatch.build_cli_command(member, 'task', '/fake', task_kind='image')
            self.assertEqual(meta['effort'], 'default (medium)')
        cmd, meta = dispatch.build_deepseek_command('/fake', task_kind='image')
        self.assertEqual(meta['effort'], 'low')
        self.assertEqual(Path(cmd[cmd.index('--patch') + 1]).name, 'low.yml')

    def test_cli_dispatch_routes_and_logs_effort(self):
        team = config.load_team()
        team['pm'] = 'codex'  # Exercise Claude as a worker without binding a main session.
        self.enterContext(patch.object(dispatch, 'load_team', return_value=team))
        with patch.object(dispatch, 'resolve_bin', return_value='/fake/claude'), \
             patch.object(dispatch.subprocess, 'run', return_value=Mock(returncode=0, stdout='ok')) as run, \
             self.assertLogs(dispatch.logger, level='INFO') as logs:
            self.assertEqual(dispatch.dispatch_cli('claude', 'task', reviewer='deepseek', task_kind='planning', terminal=False), 'ok')
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--effort') + 1], 'medium')
        self.assertIn('effort=medium (auto:planning)', '\n'.join(logs.output))

    def test_invalid_effort_by_task_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i, routes in enumerate([None, [], {'typo': 'high'}, {'code': 'medium'}]):
                with self.subTest(routes=routes):
                    team = config.load_team()
                    team['members']['deepseek']['cli']['effort_by_task_kind'] = routes
                    path = Path(tmp) / f'{i}.json'
                    path.write_text(json.dumps(team), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'effort_by_task_kind'):
                        config.load_team(path)

    def test_dispatch_effort_and_final(self):
        for requested, level in ((None, 'low'), ('off', 'off'), (' LOW ', 'low'), ('high', 'high')):
            final = json.dumps({'type': 'final', 'reason': {'kind': 'completed'}, 'text': f' {level} '})
            with self.subTest(level=level), patch.object(dispatch, 'resolve_bin', return_value='/fake/deepseek'), \
                 patch.object(dispatch.subprocess, 'run', return_value=Mock(returncode=0, stdout=final)) as run:
                self.assertEqual(dispatch.dispatch_deepseek('task', effort=requested, task_kind='research', terminal=False), level)
                self.assertIn(f'{level}.yml', ' '.join(run.call_args.args[0]))

    def test_invalid_and_missing_patch_short_circuit(self):
        with patch.object(dispatch, 'resolve_bin') as resolve, patch.object(dispatch.subprocess, 'run') as run:
            self.assertIn('[ERROR]', dispatch.dispatch_deepseek('task', effort='invalid', task_kind='research'))
            with tempfile.TemporaryDirectory() as tmp:
                self.assertIn('[ERROR]', dispatch.dispatch_deepseek('task', effort='low', patch_dir=Path(tmp), task_kind='research'))
            resolve.assert_not_called()
            run.assert_not_called()

    def test_no_model_parameter(self):
        self.assertNotIn('model', inspect.signature(dispatch.dispatch_deepseek).parameters)

    def test_cli_command_aliases_and_options(self):
        for member in ('claude', 'claude_adb', 'codex_ro', 'codex_rw'):
            command, metadata = dispatch.build_cli_command(member, 'PROMPT', '/fake')
            self.assertEqual(command[0], '/fake')
            self.assertEqual(command[-1], 'PROMPT')
            self.assertTrue(metadata['model'])
        command, metadata = dispatch.build_cli_command('antigravity', 'PROMPT', '/fake')
        self.assertEqual(command[:3], ['/fake', '--print', 'PROMPT'])
        self.assertTrue(metadata['model'])
        command, _ = dispatch.build_cli_command(
            'claude', 'prompt', '/fake', effort=' LOW ',
            add_dirs=['/tmp'], allowed_tools=['Read'],
        )
        self.assertEqual(
            command[-10:],
            ['--model', 'gpt-5', '--effort', 'low', '--add-dir', '/tmp', '--allowedTools', 'Read', '--', 'prompt'],
        )

    def test_dispatch_reuses_loaded_config_specs_and_command(self):
        team = config.load_team()
        team['pm'] = 'codex'  # Exercise Claude as a worker without binding a main session.
        self.enterContext(patch.object(dispatch, 'load_team', return_value=team))
        completed = Mock(returncode=0, stdout='ok')
        real_specs = dispatch._cli_specs
        real_build = dispatch.build_cli_command
        with patch.object(dispatch, 'load_team', wraps=dispatch.load_team) as load, \
             patch.object(dispatch, '_cli_specs', wraps=real_specs) as specs, \
             patch.object(dispatch, 'build_cli_command', wraps=real_build) as build, \
             patch.object(dispatch, 'resolve_bin', return_value='/fake/claude'), \
             patch.object(dispatch.subprocess, 'run', return_value=completed):
            result = dispatch.dispatch_cli('claude', 'task', reviewer='deepseek', task_kind='code', terminal=False)
        self.assertEqual(result, 'ok')
        load.assert_called_once_with()
        specs.assert_called_once()
        build.assert_called_once()

    def test_deepseek_sync_dispatch(self):
        final = json.dumps({'type': 'final', 'reason': {'kind': 'completed'}, 'text': ' answer '})
        for paths in (['/fake/ds'], [None, '/fake/deepseek'], [None, None]):
            with self.subTest(paths=paths), patch.object(dispatch, 'resolve_bin', side_effect=paths) as resolve, \
                 patch.object(dispatch.subprocess, 'run', return_value=Mock(returncode=0, stdout=final)) as run:
                result = dispatch.dispatch_deepseek('task', effort='low', task_kind='research', terminal=False)
                self.assertEqual([c.args[0] for c in resolve.call_args_list], ['ds', 'deepseek'][:len(paths)])
                if paths[-1] is None:
                    self.assertIn('[ERROR]', result)
                    run.assert_not_called()
                    continue
                self.assertEqual(result, 'answer')
                cmd = run.call_args.args[0]
                prefix = ['/fake/ds', 'deepseek'] if paths[0] else ['/fake/deepseek']
                self.assertEqual(cmd, prefix + [
                    '--profile', 'headless', '--patch', str(config.DEEPSEEK_PATCH_DIR / 'low.yml'),
                    '--permission-mode', 'read-only', '--json', '-',
                ])
                self.assertIn('task', run.call_args.kwargs['input'])


class McpAsyncDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    async def test_worker_budget_preflight(self):
        from cowork import mcp_server as m
        with patch.object(m._reviews, '_spawn_job') as spawn:
            for tool, args in [(m.start_deepseek_job, ('task',)), (m.start_codex_review, ('task',)),
                               (m.start_cli_job, ('deepseek_ro', 'task')), (m.start_cli_job, ('codex_ro', 'task'))]:
                for options, expected in [(dict(effort='max'), '主会话'),
                                          (dict(same_hypothesis_failures=2), '同一假设')]:
                    result = await tool(*args, task_kind='research', **options)
                    self.assertIn(expected, str(result))
            spawn.assert_not_called()

    async def test_claude_profile_mcp(self):
        from cowork import mcp_server as m
        options = dict(task_profile='design', difficulty='high', risk='xhigh', long_context=True,
                       reasoning_insufficient=True, same_hypothesis_failures=1)
        for tool, target, method in [(m.dispatch_cli, m._dispatch, 'dispatch_cli'),
                                     (m.start_cli_job, m._reviews, 'start_job')]:
            with patch.object(target, method, return_value='ok') as mock:
                await tool('claude_adb', 'task', **options)
                for k, v in options.items():
                    self.assertEqual(mock.call_args.kwargs[k], v)
        with patch.object(m._reviews.subprocess, 'Popen') as spawn:
            result = await m.start_cli_job('claude', 'task', task_kind='research', main_cli='codex',
                main_session_id='worker-test', same_hypothesis_failures=2)
            self.assertIn('同一假设', str(result))
            spawn.assert_not_called()

    async def _assert_dispatch_does_not_block_loop(self, tool, dispatch_name, *args):
        mcp_server = _load_mcp(self)
        started = threading.Event()
        release = threading.Event()

        def blocking(*_args, **_kwargs):
            started.set()
            if not release.wait(2):
                raise TimeoutError('test dispatch was not released')
            return 'finished'

        with patch.object(mcp_server._dispatch, dispatch_name, side_effect=blocking), \
             patch.object(mcp_server._locks, 'list_locks', return_value={'ok': True, 'pools': {}}):
            task = asyncio.create_task(tool(*args))
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.001)
            self.assertTrue(started.is_set())
            # Both unrelated tools must answer while the dispatch worker is blocked.
            self.assertTrue(mcp_server.check_role('codex', 'deepseek')['ok'])
            self.assertTrue(mcp_server.pool_lock('status')['ok'])
            release.set()
            self.assertEqual(await task, 'finished')

    async def test_cli_and_deepseek_run_in_worker_threads(self):
        mcp_server = _load_mcp(self)
        await self._assert_dispatch_does_not_block_loop(
            mcp_server.dispatch_cli, 'dispatch_cli', 'claude', 'task'
        )
        await self._assert_dispatch_does_not_block_loop(
            mcp_server.dispatch_deepseek, 'dispatch_deepseek', 'task'
        )

    async def test_antigravity_literal_and_pm_gate(self):
        mcp_server = _load_mcp(self)
        self.assertTrue(inspect.iscoroutinefunction(mcp_server.dispatch_cli))
        with tempfile.TemporaryDirectory() as tmp:
            ev = Path(tmp) / 'fallback.md'
            ev.write_text('verified fallback', encoding='utf-8')
            self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM='antigravity'))
            with patch.object(mcp_server._dispatch, 'resolve_bin', return_value='/fake/agy'), \
                 patch.object(mcp_server._dispatch.subprocess, 'run', return_value=Mock(returncode=0, stdout='ok')):
                denied_research = await mcp_server.dispatch_cli('antigravity', 'task', task_kind='research')
                denied_code = await mcp_server.dispatch_cli('antigravity', 'task', reviewer='deepseek', task_kind='code')
                denied_self = await mcp_server.dispatch_cli(
                    'antigravity', 'task', reviewer='deepseek', task_kind='code',
                    fallback_reason='quota_exhausted', fallback_evidence=str(ev),
                )
                allowed = await mcp_server.dispatch_cli(
                    'antigravity', 'task', reviewer='deepseek', task_kind='code',
                    fallback_reason='quota_exhausted', fallback_evidence=str(ev),
                    allow_self_cli=True, terminal=False,
                )
        self.assertIn('PM author', denied_research)
        self.assertIn('PM author', denied_code)
        self.assertIn('PM self-CLI dispatch is blocked', denied_self)
        self.assertEqual(allowed, 'ok')

    async def test_cli_extra_options_forwarded(self):
        mcp_server = _load_mcp(self)
        with patch.object(mcp_server._dispatch, 'dispatch_cli', return_value='ok') as call:
            self.assertEqual(await mcp_server.dispatch_cli('claude', 'task', add_dirs=['/tmp'], allowed_tools=['Read']), 'ok')
        self.assertEqual(call.call_args.kwargs['add_dirs'], ['/tmp'])
        self.assertEqual(call.call_args.kwargs['allowed_tools'], ['Read'])

    async def test_deepseek_gate_arguments_forwarded(self):
        m = _load_mcp(self)
        with patch.object(m._dispatch, 'dispatch_deepseek', return_value='ok') as call:
            self.assertEqual(
                await m.dispatch_deepseek(
                    'task', author='codex', task_kind='code', platform='generic',
                    fallback_reason='reason', fallback_evidence='evidence',
                    channel_fallback_reason='quota_exhausted', chatgpt_web_evidence='chat',
                ),
                'ok',
            )
        self.assertEqual(call.call_args.kwargs['author'], 'codex')
        self.assertEqual(call.call_args.kwargs['task_kind'], 'code')
        self.assertEqual(call.call_args.kwargs['platform'], 'generic')
        for key, value in (
            ('fallback_reason', 'reason'),
            ('fallback_evidence', 'evidence'),
            ('channel_fallback_reason', 'quota_exhausted'),
            ('chatgpt_web_evidence', 'chat'),
        ):
            self.assertEqual(call.call_args.kwargs[key], value)

    async def test_removed_job_tools(self):
        mcp_server = _load_mcp(self)
        for name in ('dispatch_cli_async', 'dispatch_deepseek_async', 'check_job'):
            self.assertFalse(hasattr(mcp_server, name))

    async def test_run_ego_browser_delegates(self):
        mcp_server = _load_mcp(self)
        self.assertTrue(inspect.iscoroutinefunction(mcp_server.run_ego_browser))
        with patch.object(mcp_server._dispatch, 'run_ego_browser', return_value='ego ok') as call:
            result = await mcp_server.run_ego_browser(['nodejs'], stdin_text='console.log(1)', timeout_sec=30)
            self.assertEqual(result, 'ego ok')
        call.assert_called_once_with(
            ['nodejs'],
            stdin_text='console.log(1)',
            cwd=mcp_server._dispatch.DEFAULT_CWD,
            timeout_sec=30,
        )

    def test_run_transport_cli_args(self):
        mcp_server = _load_mcp(self)
        with patch.object(mcp_server.mcp, 'run') as run_call:
            mcp_server.run([])
            run_call.assert_called_once_with(transport='stdio')
        with patch.object(mcp_server.mcp, 'run') as run_call:
            mcp_server.run(['--transport', 'streamable-http', '--host', '127.0.0.1', '--port', '8765', '--path', '/mcp'])
            run_call.assert_called_once_with(
                transport='streamable-http',
                host='127.0.0.1',
                port=8765,
                streamable_http_path='/mcp',
            )

    async def test_pool_lock_acquire_dry_run(self):
        mcp_server = _load_mcp(self)
        real_acquire = mcp_server._locks.acquire_lock
        legacy_team = {'pools': ['A', 'B']}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mcp_server._locks, 'acquire_lock', side_effect=lambda *a, **kw: real_acquire(*a, **kw, locks_dir=Path(tmp) / 'locks', team=legacy_team)):
            result = mcp_server.pool_lock('acquire', pool='A', owner='claude', task_id='task', dry_run=True)
            self.assertTrue(result['ok'])
            self.assertTrue(result['would_acquire'])
            self.assertFalse((Path(tmp) / 'locks').exists())



class McpControlTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_control_tools(self):
        m = _load_mcp(self)
        names = {tool.name for tool in asyncio.run(m.mcp.list_tools())}
        for name in ('status', 'doctor', 'check_dispatch', 'check_review', 'check_delivery'):
            self.assertTrue(callable(getattr(m, name)))
            self.assertIn(name, names)
        self.assertTrue(m.status()['ok'])
        with tempfile.TemporaryDirectory() as tmp, patch.object(m._cli, 'STATE_DIR', Path(tmp)), \
             patch.object(m, 'probe_http_mcp') as probe:
            self.assertIn('ok', m.doctor())
            probe.assert_not_called()
        self.assertTrue(m.check_dispatch('code', 'local_cli')['ok'])
        self.assertEqual(m.check_dispatch('invalid', 'local_cli')['severity'], 'S2')
        self.assertTrue(m.check_review('code', 'gpt', 'deepseek')['ok'])
        self.assertEqual(m.check_review('code', 'gpt', 'gpt')['severity'], 'S2')
        self.assertEqual(m.check_delivery('/missing', 'codex', 'deepseek', '/missing/a', '/missing/b', task_kind='code', require_matching_fingerprint=True)['severity'], 'S2')
        with patch.object(m._cli, 'status', side_effect=RuntimeError('failure')):
            self.assertEqual(m.status()['severity'], 'S2')

    def test_role_and_lock_runtime_error_contract(self):
        m = _load_mcp(self)
        with patch.object(m._gate, 'check_role', side_effect=RuntimeError('failure')), patch.object(m._locks, 'list_locks', side_effect=RuntimeError('failure')):
            self.assertFalse(m.check_role('claude', 'deepseek')['ok'])
            self.assertFalse(m.pool_lock('status')['ok'])

    def test_pool_lock_reclaim_forwarded(self):
        m = _load_mcp(self)
        with patch.object(m._locks, 'release_lock', return_value={'ok': True}) as call:
            m.pool_lock('release', pool='A', reclaim_stale=True)
        self.assertTrue(call.call_args.kwargs['reclaim_stale'])

    def test_tool_annotations(self):
        m = _load_mcp(self)
        tools = {tool.name: tool.annotations.model_dump(by_alias=True) for tool in asyncio.run(m.mcp.list_tools())}
        read_only = (
            'probe_team', 'read_codex_review', 'read_job', 'check_role',
            'status', 'doctor', 'check_dispatch', 'check_review', 'check_delivery',
        )
        non_destructive = (
            'start_codex_review', 'start_cli_job', 'start_deepseek_job',
            'dispatch_deepseek', 'pool_lock', 'quota', 'dispatch_cli', 'run_ego_browser',
            'novel_gate',
        )
        for name in read_only:
            self.assertTrue(tools[name]['readOnlyHint'], name)
            self.assertFalse(tools[name]['destructiveHint'], name)
            self.assertTrue(tools[name]['idempotentHint'], name)
        for name in non_destructive:
            self.assertFalse(tools[name]['readOnlyHint'], name)
            self.assertFalse(tools[name]['destructiveHint'], name)

    def test_reviews_migrate_legacy_table(self):
        import sqlite3
        from contextlib import closing
        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)):
            folder = Path(tmp) / 'codex-reviews'
            folder.mkdir()
            with closing(sqlite3.connect(folder / 'reviews.sqlite3')) as db, db:
                db.execute('CREATE TABLE reviews (id TEXT PRIMARY KEY, status TEXT, result TEXT, deadline REAL)')
                db.execute("INSERT INTO reviews VALUES ('old', 'running', NULL, NULL)")
            with reviews.database() as db:
                self.assertEqual(db.execute('SELECT id, pid FROM reviews').fetchone(), ('old', None))
            self.assertEqual(reviews.read('old'), {'status': 'running'})

    def test_reviews_dead_pid_releases_slot(self):
        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)), \
             patch.object(reviews, '_pid_alive', return_value=True) as alive, patch.object(reviews, '_ps', return_value='start'), patch.object(reviews.time, 'time', return_value=1000), \
             patch.object(reviews.subprocess, 'Popen', return_value=Mock(pid=456)):
            with reviews.database() as db:
                db.executemany("INSERT INTO reviews (id, status, pid) VALUES (?, 'running', ?)",
                               [('dead', 123), ('a', 2), ('b', 3), ('c', 4)])
            self.assertIsNone(reviews._spawn_job({}, None)[0])
            alive.side_effect = lambda pid, start: pid != 123
            key, error = reviews._spawn_job({}, None)
            self.assertIsNone(error)
            with reviews.database() as db:
                self.assertEqual(db.execute("SELECT status, result, deadline FROM reviews WHERE id='dead'").fetchone(),
                                 ('failed', '后台任务进程已意外退出（无结果写回）', 1600))
                self.assertEqual(db.execute('SELECT pid, proc_start FROM reviews WHERE id=?', (key,)).fetchone(), (456, 'start'))
                self.assertEqual(db.execute("SELECT count(*) FROM reviews WHERE status='running'").fetchone(), (4,))

    def test_read_ignores_unrelated_expiry_under_write_lock(self):
        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)), \
             patch.object(reviews, '_pid_alive', return_value=True) as alive:
            with reviews.database() as db:
                db.execute("INSERT INTO reviews(id,status,result,deadline,pid,proc_start) VALUES "
                           "('expired','running',NULL,1,NULL,NULL), "
                           "('done','completed','ok',NULL,NULL,NULL), "
                           "('live','running',NULL,?,123,'start')", (reviews.time.time() + 60,))
            with reviews.database(cleanup=False) as writer:
                writer.execute('BEGIN IMMEDIATE')
                start = reviews.time.monotonic()
                self.assertEqual(reviews.read('done', wait_sec=0), {'status': 'completed', 'result': 'ok'})
                self.assertEqual(reviews.read('live', wait_sec=0), {'status': 'running'})
                self.assertLess(reviews.time.monotonic() - start, 1.0)
                alive.assert_called_once_with(123, 'start')
            self.assertEqual(reviews.read('expired')['status'], 'failed')

    def test_real_worker_killed_without_timeout(self):
        from cowork import reviews
        _sandbox_process_info(self, reviews)
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)), \
             reviews.subprocess.Popen(['sleep', '5']) as child:
            start = reviews._ps(child.pid, 'lstart=')
            self.assertTrue(start)
            with reviews.database() as db:
                db.execute("INSERT INTO reviews(id,status,pid,proc_start) VALUES('job','running',?,?)", (child.pid, start))
            self.assertEqual(reviews.read('job')['status'], 'running')
            child.kill()
            if hasattr(reviews.os, 'waitid'):
                reviews.os.waitid(reviews.os.P_PID, child.pid, reviews.os.WEXITED | reviews.os.WNOWAIT)
            else:
                reviews.time.sleep(0.1)
            with patch.object(reviews.subprocess, 'Popen', side_effect=AssertionError('unexpected spawn')):
                self.assertEqual(reviews.read('job')['status'], 'failed')

    def test_pid_reuse_and_zombie(self):
        from cowork import reviews
        with patch.object(reviews.os, 'waitpid', side_effect=ChildProcessError), \
             patch.object(reviews.subprocess, 'run') as ps:
            ps.return_value = Mock(returncode=0, stdout='S   new start   ')
            self.assertTrue(reviews._pid_alive(123, 'new start'))
            self.assertFalse(reviews._pid_alive(123, 'old start'))
            ps.return_value.stdout = 'Z+  new start'
            self.assertFalse(reviews._pid_alive(123))

    def test_reviews_wal_read_during_write(self):
        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)):
            with reviews.database() as db:
                self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('wal',))
                self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone(), (5000,))
                db.execute("INSERT INTO reviews(id,status) VALUES('job','running')")
            with reviews.database() as writer:
                writer.execute("UPDATE reviews SET status='completed'")
                self.assertEqual(reviews.read('job')['status'], 'running')

    def test_reviews_final_write_retries(self):
        import io
        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)):
            with reviews.database() as db:
                db.execute("INSERT INTO reviews(id,status) VALUES('job','running')")
            locked = reviews.sqlite3.OperationalError('database is locked')
            with patch.object(reviews, 'database', side_effect=[locked, locked, reviews.database()]) as connect, \
                 patch.object(sys, 'stdin', io.StringIO('{}')), patch.object(reviews, 'dispatch_cli', return_value='done') as work:
                reviews.run('job')
            self.assertEqual(connect.call_count, 3)
            work.assert_called_once()
            res = reviews.read('job')
            self.assertEqual(res['status'], 'completed')
            self.assertEqual(res['result'], 'done')
            self.assertEqual(Path(res['output_file']).read_text(encoding='utf-8'), 'done')

    def test_reviews_run_preserves_exception(self):
        for kind in ('cli', 'deepseek', None):
            with self.subTest(kind=kind):
                self._check_worker_exception(kind)

    def _check_worker_exception(self, kind):
        import io
        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)), \
             patch.object(sys, 'stdin', io.StringIO(json.dumps({'kind': kind, 'request': {'member': 'claude'}} if kind else {}))), \
             patch.object(reviews, 'dispatch_deepseek' if kind == 'deepseek' else 'dispatch_cli', side_effect=RuntimeError('boom' * 200)):
            with reviews.database() as db:
                db.execute("INSERT INTO reviews (id, status) VALUES ('job', 'running')")
            reviews.run('job')
            result = reviews.read('job')
            self.assertEqual(result['status'], 'failed')
            self.assertIn('RuntimeError: boom', result['result'])
            self.assertEqual(len(result['result']), 500)

    def test_read_codex_review_long_poll(self):
        m = _load_mcp(self)
        with patch.object(m._reviews, 'read', return_value={'status': 'completed', 'result': 'ok'}) as call:
            result = asyncio.run(m.read_codex_review('abc'))
        self.assertEqual(result, {'status': 'completed', 'result': 'ok'})
        call.assert_called_once_with('abc', wait_sec=0, include_result=True)

        from cowork import reviews
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews, 'STATE_DIR', Path(tmp)):
            with reviews.database() as db:
                db.execute("INSERT INTO reviews (id, status, result, deadline) VALUES (?, 'running', NULL, ?)", ('k1', 9999999999.0))
            self.assertEqual(reviews.read('k1', wait_sec=0), {'status': 'running'})

            def finish_soon():
                import time
                time.sleep(0.05)
                with reviews.database() as db:
                    db.execute("UPDATE reviews SET status='completed', result='done' WHERE id='k1'")

            worker = threading.Thread(target=finish_soon)
            worker.start()
            result = reviews.read('k1', wait_sec=2, poll_interval=0.02)
            worker.join()
            self.assertEqual(result, {'status': 'completed', 'result': 'done'})

    def test_unified_async_cli_and_deepseek_jobs(self):
        m = _load_mcp(self)
        from cowork import reviews
        _sandbox_process_info(self, reviews)
        import io

        with patch.dict(os.environ, COWORK_ACTIVE_PM='antigravity'), \
             tempfile.TemporaryDirectory() as tmp, \
             patch.object(reviews, 'STATE_DIR', Path(tmp)), \
             patch.object(reviews.quota, 'COOLDOWN_FILE', Path(tmp) / 'quota.json'):
            with patch.object(reviews.subprocess, 'Popen') as popen:
                bad_cli = asyncio.run(m.start_cli_job('claude', 'hello', task_kind='code'))
                bad_deepseek = asyncio.run(m.start_deepseek_job('hello'))
                bad_cwd = asyncio.run(m.start_cli_job('claude', 'hello', cwd=str(Path(tmp) / 'missing'), reviewer='deepseek', task_kind='code'))
                bad_legacy_prompt = asyncio.run(m.start_codex_review('', task_kind='doc_review'))
                bad_legacy_cwd = asyncio.run(m.start_codex_review('hello', cwd=str(Path(tmp) / 'missing'), task_kind='doc_review'))
                bad_kind = reviews.start_job('invalid', timeout_sec=10)
                bad_timeout = reviews.start_job('cli', member='claude', prompt='hi', reviewer='deepseek', task_kind='code', timeout_sec=0)
            self.assertIn('reviewer', bad_cli['error'])
            self.assertIn('task_kind', bad_deepseek['error'])
            self.assertIn('工作目录', bad_cwd['error'])
            self.assertIn('prompt', bad_legacy_prompt['error'])
            self.assertIn('工作目录', bad_legacy_cwd['error'])
            self.assertIn('不支持', bad_kind['error'])
            self.assertIn('timeout_sec', bad_timeout['error'])
            popen.assert_not_called()
            with reviews.database() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM reviews').fetchone()[0], 0)

            with patch.object(reviews.subprocess, 'Popen', side_effect=OSError('spawn boom')):
                spawn_err = asyncio.run(m.start_cli_job('claude', 'hello', reviewer='deepseek', task_kind='code', timeout_sec=60))
            self.assertIn('启动后台任务进程失败', spawn_err['error'])
            with reviews.database() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM reviews').fetchone()[0], 0)

            captured = []
            def fake_popen(cmd, **kwargs):
                stdin_file = kwargs['stdin']
                captured.append((cmd[-1], stdin_file.read().decode('utf-8')))
                return Mock(pid=reviews.os.getpid())

            start = reviews._ps(reviews.os.getpid(), 'lstart=')
            with patch.object(reviews.subprocess, 'Popen', side_effect=fake_popen), \
                 patch.object(reviews, '_ps', side_effect=[start, 'S ' + start, start]):
                cli_started = asyncio.run(m.start_cli_job(
                    'claude', 'implement slice', reviewer='deepseek', task_kind='code', timeout_sec=120,
                ))
                deepseek_started = asyncio.run(m.start_deepseek_job(
                    'review diff', author='claude', task_kind='code', effort='high', timeout_sec=180,
                ))
            self.assertIn('job_id', cli_started)
            self.assertIn('job_id', deepseek_started)
            self.assertEqual(len(captured), 2)
            self.assertTrue(Path(cli_started['meta_file']).is_file())
            running_cli = asyncio.run(m.read_job(cli_started['job_id']))
            self.assertEqual(running_cli['status'], 'running')
            self.assertEqual(running_cli['output_file'], cli_started['output_file'])

            with patch.object(reviews, 'dispatch_cli', return_value='claude finished') as d_cli, \
                 patch.object(reviews, 'dispatch_deepseek', return_value='deepseek PASS') as d_deepseek:
                with patch.object(sys, 'stdin', io.StringIO(captured[0][1])):
                    reviews.run(captured[0][0])
                with patch.object(sys, 'stdin', io.StringIO(captured[1][1])):
                    reviews.run(captured[1][0])
            d_cli.assert_called_once()
            d_deepseek.assert_called_once()
            cli_done = asyncio.run(m.read_job(cli_started['job_id']))
            self.assertEqual(cli_done['status'], 'completed')
            self.assertEqual(cli_done['result'], 'claude finished')
            self.assertEqual(Path(cli_done['output_file']).read_text(encoding='utf-8'), 'claude finished')
            deepseek_done = asyncio.run(m.read_job(deepseek_started['job_id'], include_result=False))
            self.assertEqual(deepseek_done['status'], 'completed')
            self.assertNotIn('result', deepseek_done)
            self.assertEqual(Path(deepseek_done['output_file']).read_text(encoding='utf-8'), 'deepseek PASS')
            # Disk persistence survives SQLite TTL deletion.
            with reviews.database(cleanup=False) as db:
                db.execute('DELETE FROM reviews WHERE id=?', (deepseek_started['job_id'],))
            disk_fallback = asyncio.run(m.read_job(deepseek_started['job_id']))
            self.assertEqual(disk_fallback['status'], 'completed')
            self.assertEqual(disk_fallback['result'], 'deepseek PASS')

    def test_real_cross_process_detached_worker_and_timeout_convergence(self):
        m = _load_mcp(self)
        from cowork import reviews
        _sandbox_process_info(self, reviews)
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / '.local' / 'bin'
            bin_dir.mkdir(parents=True)
            fake_agy = bin_dir / 'agy'
            fake_agy.write_text(
                '#!/bin/sh\n'
                'if [ "$2" = "FAIL_NOW" ]; then echo "boom" >&2; exit 2; fi\n'
                'if [ "$2" = "SLEEP_NOW" ]; then sleep 5; exit 0; fi\n'
                'echo "REAL_DETACHED_OK:$2"\n',
                encoding='utf-8',
            )
            fake_agy.chmod(0o755)
            ev = root / 'fallback.md'
            ev.write_text('verified fallback', encoding='utf-8')
            state_dir = root / 'state'

            with patch.dict(os.environ, {'HOME': str(root), 'COWORK_USAGE_FILE': str(root / 'usage.jsonl')}), \
                 patch.object(reviews, 'STATE_DIR', state_dir), \
                 patch.object(reviews.quota, 'COOLDOWN_FILE', root / 'quota.json'):
                # Relative cwd resolves against caller cwd before detached worker starts in src/.
                old_cwd = os.getcwd()
                try:
                    os.chdir(root)
                    ok_job = asyncio.run(m.start_cli_job(
                        'antigravity', 'PING', cwd='.', timeout_sec=30,
                        reviewer='deepseek', task_kind='code',
                        fallback_reason='test_real_detached', fallback_evidence=str(ev),
                        allow_self_cli=True, terminal=False,
                    ))
                finally:
                    os.chdir(old_cwd)
                self.assertIn('job_id', ok_job)
                ok_res = asyncio.run(m.read_job(ok_job['job_id'], wait_sec=10))
                self.assertEqual(ok_res['status'], 'completed')
                self.assertEqual(ok_res['result'], 'REAL_DETACHED_OK:PING')
                self.assertEqual(Path(ok_res['output_file']).read_text(encoding='utf-8'), 'REAL_DETACHED_OK:PING')

                fail_job = asyncio.run(m.start_cli_job(
                    'antigravity', 'FAIL_NOW', cwd=str(root), timeout_sec=30,
                    reviewer='deepseek', task_kind='code',
                    fallback_reason='test_real_detached', fallback_evidence=str(ev),
                    allow_self_cli=True, terminal=False,
                ))
                self.assertIn('job_id', fail_job)
                fail_res = asyncio.run(m.read_job(fail_job['job_id'], wait_sec=10))
                self.assertEqual(fail_res['status'], 'failed')
                self.assertIn('exit=2', fail_res['result'])

                timeout_job = asyncio.run(m.start_cli_job(
                    'antigravity', 'SLEEP_NOW', cwd=str(root), timeout_sec=1,
                    reviewer='deepseek', task_kind='code',
                    fallback_reason='test_real_detached', fallback_evidence=str(ev),
                    allow_self_cli=True, terminal=False,
                ))
                self.assertIn('job_id', timeout_job)
                timeout_res = asyncio.run(m.read_job(timeout_job['job_id'], wait_sec=10))
                self.assertEqual(timeout_res['status'], 'failed')
                self.assertIn('执行超时', timeout_res['result'])

                with reviews.database() as db:
                    db.execute("INSERT INTO reviews (id, status, result, deadline) VALUES (?, 'running', NULL, ?)", ('expired-1', time.time() - 5))
                expired = asyncio.run(m.read_job('expired-1', wait_sec=0))
                self.assertEqual(expired, {'status': 'failed', 'result': '任务未在期限内写回结果'})


    def test_status_runtime_fingerprint_and_stale_detection(self):
        m = _load_mcp(self)
        st = m.status()
        self.assertTrue(st['ok'])
        rt = st['mcp_runtime']
        self.assertIsInstance(rt['pid'], int)
        self.assertTrue(rt['started_at'])
        self.assertGreaterEqual(rt['tool_count'], 17)
        for required in ('start_deepseek_job', 'start_cli_job', 'read_job', 'status'):
            self.assertIn(required, rt['tools'])
        self.assertEqual(len(rt['boot_sha256']), 64)
        self.assertEqual(rt['boot_sha256'], rt['disk_sha256'])
        self.assertFalse(rt['stale'])

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)
            (pkg / 'a.py').write_text('x = 1\n', encoding='utf-8')
            boot_sha = m._package_sha256(pkg)
            fresh = m._runtime_info(package_dir=pkg, boot_sha256=boot_sha)
            self.assertFalse(fresh['stale'])
            (pkg / 'a.py').write_text('x = 2\n', encoding='utf-8')
            stale = m._runtime_info(package_dir=pkg, boot_sha256=boot_sha)
            self.assertTrue(stale['stale'])
            self.assertNotEqual(stale['boot_sha256'], stale['disk_sha256'])

    def test_sync_dispatch_docstrings_guide_to_async_jobs(self):
        m = _load_mcp(self)
        tools = {tool.name: tool.description or '' for tool in asyncio.run(m.mcp.list_tools())}
        for name, async_tool in (('dispatch_cli', 'start_cli_job'), ('dispatch_deepseek', 'start_deepseek_job')):
            self.assertIn('<45s', tools[name])
            self.assertIn('high', tools[name])
            self.assertIn('max', tools[name])
            self.assertIn(async_tool, tools[name])
            self.assertIn('read_job', tools[name])
            self.assertIn('60s', tools[name])

    def test_parse_mcp_payload_and_http_probe(self):
        m = _load_mcp(self)
        plain = m.parse_mcp_payload(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"status"}]}}', 'application/json')
        self.assertEqual(plain['result']['tools'][0]['name'], 'status')

        sse_multi = (
            b'event: message\n'
            b'data: {"jsonrpc":"2.0","id":99,"result":{"other":true}}\n\n'
            b'event: message\n'
            b'data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"start_deepseek_job"}]}}\n\n'
        )
        parsed_sse = m.parse_mcp_payload(sse_multi, 'text/event-stream', expected_id=2)
        self.assertEqual(parsed_sse['id'], 2)
        self.assertEqual(parsed_sse['result']['tools'][0]['name'], 'start_deepseek_job')

        with self.assertRaises(ValueError):
            m.parse_mcp_payload(sse_multi, 'text/event-stream', expected_id=7)
        with self.assertRaises(ValueError):
            m.parse_mcp_payload(b'event: ping\n\n', 'text/event-stream')

        full_tools = [{'name': name} for name in m._REQUIRED_ASYNC_TOOLS]
        fresh_status = {
            'ok': True,
            'mcp_runtime': {'pid': 12345, 'stale': False, 'boot_sha256': 'abc', 'disk_sha256': 'abc'},
        }
        with patch.object(
            m,
            '_post_jsonrpc',
            side_effect=[
                ({'jsonrpc': '2.0', 'id': 1, 'result': {}}, 'sid-1'),
                ({}, 'sid-1'),
                ({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': full_tools}}, 'sid-1'),
                ({'jsonrpc': '2.0', 'id': 3, 'result': {'structuredContent': fresh_status}}, 'sid-1'),
            ],
        ):
            ok_probe = m.probe_http_mcp('http://loopback.test/mcp', expected_pid=12345)
        self.assertTrue(ok_probe['ok'])
        self.assertTrue(ok_probe['pid_matched'])
        self.assertEqual(ok_probe['errors'], [])

        # Stale server must fail probe even when all 17 tools exist.
        stale_status = {
            'ok': True,
            'mcp_runtime': {'pid': 12345, 'stale': True, 'boot_sha256': 'old', 'disk_sha256': 'new'},
        }
        with patch.object(
            m,
            '_post_jsonrpc',
            side_effect=[
                ({'jsonrpc': '2.0', 'id': 1, 'result': {}}, 'sid-s'),
                ({}, 'sid-s'),
                ({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': full_tools}}, 'sid-s'),
                ({'jsonrpc': '2.0', 'id': 3, 'result': {'content': [{'type': 'text', 'text': json.dumps(stale_status)}]}}, 'sid-s'),
            ],
        ):
            stale_probe = m.probe_http_mcp('http://loopback.test/mcp', expected_pid=12345)
        self.assertFalse(stale_probe['ok'])
        self.assertTrue(any('stale=true' in err for err in stale_probe['errors']))

        # PID mismatch must fail probe.
        with patch.object(
            m,
            '_post_jsonrpc',
            side_effect=[
                ({'jsonrpc': '2.0', 'id': 1, 'result': {}}, 'sid-p'),
                ({}, 'sid-p'),
                ({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': full_tools}}, 'sid-p'),
                ({'jsonrpc': '2.0', 'id': 3, 'result': {'structuredContent': fresh_status}}, 'sid-p'),
            ],
        ):
            mismatch_probe = m.probe_http_mcp('http://loopback.test/mcp', expected_pid=99999)
        self.assertFalse(mismatch_probe['ok'])
        self.assertFalse(mismatch_probe['pid_matched'])

        # Bool id=true must NOT match int id=1 in SSE or JSON-RPC responses, and error:null must be rejected.
        sse_bool_spoof = (
            b'event: message\n'
            b'data: {"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"denied"}}\n\n'
            b'event: message\n'
            b'data: {"jsonrpc":"2.0","id":true,"result":{}}\n\n'
        )
        picked = m.parse_mcp_payload(sse_bool_spoof, 'text/event-stream', expected_id=1)
        self.assertIn('error', picked)
        self.assertIs(type(picked['id']), int)

        # JSON-RPC error (including error:null), bool id, mismatched id, or non-dict result must raise ValueError.
        for bad_init in (
            {'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32000, 'message': 'fail'}},
            {'jsonrpc': '2.0', 'id': 1, 'error': None, 'result': {}},
            {'jsonrpc': '2.0', 'id': True, 'result': {}},
            {'jsonrpc': '2.0', 'id': 42, 'result': {}},
            {'jsonrpc': '2.0', 'id': 1, 'result': ['not-a-dict']},
        ):
            with patch.object(m, '_post_jsonrpc', return_value=(bad_init, 'sid-err')):
                with self.assertRaises(ValueError):
                    m.probe_http_mcp('http://loopback.test/mcp')

        with patch.object(m, 'probe_http_mcp', return_value={'ok': True, 'tool_count': 17}) as call:
            with self.assertRaises(SystemExit) as cm:
                m.run(['--probe', '--host', '127.0.0.1', '--port', '8765', '--path', '/mcp', '--expected-pid', '4321'])
            self.assertEqual(cm.exception.code, 0)
            self.assertEqual(call.call_args.kwargs['expected_pid'], 4321)

        with patch.object(m, 'probe_http_mcp', return_value={'ok': False, 'errors': ['stale=true']}):
            with self.assertRaises(SystemExit) as cm:
                m.run(['--probe', '--host', '127.0.0.1', '--port', '8765', '--path', '/mcp'])
            self.assertEqual(cm.exception.code, 1)

    def test_restart_script_pid_zero_and_cmdline_identity(self):
        import os
        import subprocess
        script = ROOT / 'tools' / 'restart_cowork_http_mcp.sh'
        py_bin = str(ROOT / 'tools' / '.venv' / 'bin' / 'python')
        entry = str(ROOT / 'tools' / 'cowork_mcp.py')
        env_lib = dict(os.environ, COWORK_MCP_LIB_ONLY='1', COWORK_MCP_PORT='18765')

        # 1. Isolated PID validation: 0, negative, and non-numeric must be rejected without signaling.
        for bad_pid in ('0', '-1', 'abc', ''):
            res = subprocess.run(
                ['bash', '-c', f'source "$1" && is_positive_pid "$2"', '_', str(script), bad_pid],
                capture_output=True, text=True, env=env_lib,
            )
            self.assertNotEqual(res.returncode, 0, f'bad pid should fail: {bad_pid!r}')
        ok_pid = subprocess.run(
            ['bash', '-c', 'source "$1" && is_positive_pid "12345"', '_', str(script)],
            capture_output=True, text=True, env=env_lib,
        )
        self.assertEqual(ok_pid.returncode, 0)

        # 2. Positive cases including real space-containing repo path must match.
        positives = [
            f'{py_bin} {entry} --transport streamable-http --host 127.0.0.1 --port 18765 --path /mcp',
            f'{py_bin} -B {entry} --transport=streamable-http --port=18765',
            'python3 -B -m cowork.mcp_server --transport streamable-http --port 18765',
        ]
        for cmdline in positives:
            with self.subTest(positive=cmdline):
                res = subprocess.run(
                    ['bash', '-c', 'source "$1" && matches_cowork_http_cmdline "$2"', '_', str(script), cmdline],
                    capture_output=True, text=True, env=env_lib,
                )
                self.assertEqual(res.returncode, 0, f'valid cmdline rejected: {cmdline}')

        # 3. Counterexamples (including script-before-module spoof) must be rejected and never kill live process.
        counterexamples = [
            'python3 -m http.server 18765 --directory /tmp/cowork_mcp.py-docs',
            'python3 /tmp/test_cowork_mcp.py',
            'python3 /tmp/other.py -m cowork.mcp_server --transport streamable-http --port 18765',
            'python3-worker -m cowork.mcp_server --transport streamable-http --port 18765',
            '/opt/bin/python3-helper -m cowork.mcp_server --transport streamable-http --port 18765',
            f'{py_bin} {entry} --transport stdio',
            f'{py_bin} {entry} --probe --port 18765',
            f'{py_bin} {entry} --transport streamable-http --port 9999',
        ]
        sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            live_pid = sleeper.pid
            for cmdline in counterexamples:
                with self.subTest(cmdline=cmdline), tempfile.TemporaryDirectory() as tmp:
                    fake_bin = Path(tmp) / 'bin'
                    fake_bin.mkdir()
                    pid_file = Path(tmp) / 'mcp.pid'
                    pid_file.write_text('0\n', encoding='utf-8')
                    (fake_bin / 'lsof').write_text(f'#!/bin/sh\necho {live_pid}\n', encoding='utf-8')
                    (fake_bin / 'ps').write_text(f'#!/bin/sh\nprintf "%s\n" {json.dumps(cmdline)}\n', encoding='utf-8')
                    (fake_bin / 'lsof').chmod(0o755)
                    (fake_bin / 'ps').chmod(0o755)
                    env = dict(
                        os.environ,
                        PATH=f'{fake_bin}:{os.environ.get("PATH", "")}',
                        COWORK_MCP_PORT='18765',
                        COWORK_MCP_PID_FILE=str(pid_file),
                    )
                    res = subprocess.run(['bash', str(script)], capture_output=True, text=True, env=env)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn('refusing to stop non-cowork listener', res.stderr)
                    self.assertIsNone(sleeper.poll(), 'live unrelated process must not be killed')
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    def test_probe_http_mcp_e2e_and_doctor_e2e(self):
        m = _load_mcp(self)
        from cowork import cli as cowork_cli

        l1_ok = {
            'ok': True,
            'url': 'http://loopback.test/mcp',
            'tool_count': 18,
            'tools': sorted(list(m._REQUIRED_ASYNC_TOOLS) + ['novel_gate']),
            'missing_required_tools': [],
            'runtime': {'pid': 71631, 'stale': False, 'boot_sha256': 'a' * 64, 'disk_sha256': 'a' * 64},
            'expected_pid': 71631,
            'pid_matched': True,
            'errors': [],
        }
        def fake_call(_url, tool_name, _args, **_kw):
            return {'tool': tool_name, 'ok': True, 'latency_ms': 12.5, 'status': 'unknown' if tool_name == 'read_job' else True}

        with patch.object(m, 'probe_http_mcp', return_value=dict(l1_ok)), \
             patch.object(m, '_single_e2e_tool_call', side_effect=fake_call):
            res = m.probe_http_mcp_e2e('http://loopback.test/mcp', expected_pid=71631, concurrency=6)
        self.assertTrue(res['ok'])
        self.assertTrue(res['l2_concurrency']['ok'])
        self.assertEqual(res['l2_concurrency']['succeeded'], 6)
        self.assertEqual(res['l2_concurrency']['failed'], 0)
        self.assertTrue(res['l3_contract']['ok'])
        self.assertTrue(res['l3_contract']['has_novel_gate'])

        # doctor --e2e fails cleanly when HTTP MCP is offline.
        with patch.object(cowork_cli, '_http_mcp_health', return_value={'running': False, 'pid': None, 'ok': True, 'stale': False}):
            doc_offline = cowork_cli.doctor(e2e=True)
        self.assertFalse(doc_offline['ok'])
        self.assertFalse(doc_offline['e2e']['ok'])

        # doctor --e2e passes when HTTP MCP is online and e2e probe succeeds.
        with patch.object(cowork_cli, '_http_mcp_health', return_value={'running': True, 'pid': 71631, 'ok': True, 'stale': False}), \
             patch.object(m, 'probe_http_mcp_e2e', return_value={'ok': True, 'duration_ms': 25.0}) as e2e_call:
            doc_online = cowork_cli.doctor(e2e=True)
        e2e_call.assert_called_once()
        self.assertTrue(doc_online['e2e']['ok'])


class NovelGateTests(unittest.TestCase):
    def _make_studio(self, tmp: str) -> tuple[Path, Path]:
        studio = (Path(tmp) / 'writing-project').resolve()
        book = studio / '长篇' / '测试书目'
        vol = book / '正文' / '第一卷'
        vol.mkdir(parents=True)
        (studio / 'manage.py').write_text('# stub\n', encoding='utf-8')
        (studio / '.active-book').write_text('长篇/测试书目\n', encoding='utf-8')
        (vol / '第110章 坡肩断了.md').write_text('测试正文\n', encoding='utf-8')
        (vol / '第111章 脚下那条路.md').write_text('测试正文\n', encoding='utf-8')
        return studio, book

    def test_gate_runs_check_and_score_with_structured_args(self):
        from cowork import novel_gate
        with tempfile.TemporaryDirectory() as tmp:
            studio, book = self._make_studio(tmp)
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                self.assertFalse(kwargs['shell'])
                self.assertEqual(kwargs['cwd'], str(studio))
                return Mock(returncode=0, stdout=json.dumps({'ok': True, 'cmd': cmd[3]}), stderr='')

            with patch.object(novel_gate.subprocess, 'run', side_effect=fake_run):
                res = novel_gate.run_novel_gate('gate', chapters=[110, 111], studio_root=studio)

            self.assertTrue(res['ok'])
            self.assertEqual(res['book'], '长篇/测试书目')
            self.assertEqual(len(res['chapters']), 2)
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[0][0][3], 'check-chapter')
            self.assertIn('--guardrails', calls[0][0])
            self.assertIn('--json', calls[0][0])
            self.assertEqual(calls[1][0][3:7], ['score-100', '--project-root', str(book), '--chapter'])
            self.assertEqual(calls[1][0][7], '110')

    def test_compile_daily_status_fact_prep_and_fact_submit(self):
        from cowork import novel_gate
        with tempfile.TemporaryDirectory() as tmp:
            studio, book = self._make_studio(tmp)
            receipt = book / 'ch110_fact.json'
            receipt.write_text('{"chapter": 110}\n', encoding='utf-8')
            cmds = []

            def fake_run(cmd, **_kwargs):
                cmds.append(cmd[3:])
                return Mock(returncode=0, stdout='{"ok": true}', stderr='')

            with patch.object(novel_gate.subprocess, 'run', side_effect=fake_run):
                self.assertTrue(novel_gate.run_novel_gate('compile', studio_root=studio)['ok'])
                self.assertTrue(novel_gate.run_novel_gate('daily_status', studio_root=studio)['ok'])
                self.assertTrue(novel_gate.run_novel_gate('fact_prep', chapters=[110], studio_root=studio)['ok'])
                self.assertTrue(novel_gate.run_novel_gate('fact_submit', receipt_path='ch110_fact.json', studio_root=studio)['ok'])
                self.assertTrue(novel_gate.run_novel_gate('status', studio_root=studio)['ok'])

            self.assertEqual(cmds[0], ['compile', '--project-root', str(book), '--json'])
            self.assertEqual(cmds[1], ['daily-status', '--project-root', str(book), '--json'])
            self.assertEqual(cmds[2], ['fact-prep', '--project-root', str(book), '--chapter', '110', '--json'])
            self.assertEqual(cmds[3], ['fact-submit', '--project-root', str(book), str(receipt.resolve()), '--json'])
            self.assertEqual(cmds[4], ['status', '--json'])

    def test_validation_and_path_escape_rejected(self):
        from cowork import novel_gate
        with tempfile.TemporaryDirectory() as tmp:
            studio, _book = self._make_studio(tmp)
            outside = Path(tmp) / 'outside.json'
            outside.write_text('{}\n', encoding='utf-8')
            with patch.object(novel_gate.subprocess, 'run') as run:
                self.assertFalse(novel_gate.run_novel_gate('rm_rf', studio_root=studio)['ok'])
                self.assertFalse(novel_gate.run_novel_gate('check', chapters=[], studio_root=studio)['ok'])
                self.assertFalse(novel_gate.run_novel_gate('check', chapters=[True], studio_root=studio)['ok'])
                self.assertFalse(novel_gate.run_novel_gate('check', chapters=[999], studio_root=studio)['ok'])
                self.assertFalse(novel_gate.run_novel_gate('compile', book='../escape', studio_root=studio)['ok'])
                self.assertFalse(novel_gate.run_novel_gate('fact_submit', receipt_path=str(outside), studio_root=studio)['ok'])
                self.assertFalse(novel_gate.run_novel_gate('status', timeout_sec=True, studio_root=studio)['ok'])
                run.assert_not_called()

    def test_mcp_novel_gate_delegates(self):
        m = _load_mcp(self)
        self.assertTrue(inspect.iscoroutinefunction(m.novel_gate))
        with patch.object(m._novel_gate, 'run_novel_gate', return_value={'ok': True, 'action': 'gate'}) as call:
            result = asyncio.run(m.novel_gate('gate', chapters=[110, 111], profile='apocalypse'))
        self.assertEqual(result, {'ok': True, 'action': 'gate'})
        call.assert_called_once_with(
            'gate',
            chapters=[110, 111],
            book=None,
            receipt_path=None,
            profile='apocalypse',
            guardrails=True,
            timeout_sec=120,
        )


if __name__ == '__main__':
    unittest.main()
