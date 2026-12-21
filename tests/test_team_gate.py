import hashlib
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import manage
from tools import team_gate
from cowork.cli import gate_main
from tests._helpers import patch_unpaused_team


class TeamGateTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ('brief.md', 'thread.md', 'author.log', 'review.md'):
            (self.root / name).write_text('evidence', encoding='utf-8')
        self.delivery = dict(task_dir=self.root, author='codex', reviewer='deepseek', author_log=self.root / 'author.log', review_file=self.root / 'review.md')

    def test_role(self):
        team = team_gate.load_team()
        pm = 'deepseek'  # explicit PM fixture
        pm_reviewer = next(
            mid for mid, cfg in team['members'].items()
            if mid != pm and cfg['family'] != team['members'][pm]['family']
            and mid in ('codex', 'deepseek', 'antigravity', 'claude')
        )
        self.assertTrue(team_gate.check_role('codex', 'deepseek')['ok'])
        self.assertTrue(team_gate.check_role('antigravity', 'deepseek')['ok'])
        with self.assertRaisesRegex(ValueError, 'PM author'):
            team_gate.check_role(pm, pm_reviewer)
        self.assertTrue(team_gate.check_role(pm, pm_reviewer, fallback_reason='fallback', fallback_evidence=self.root / 'review.md')['ok'])
        for author, reviewer in [('codex', 'claude'), ('codex', 'codex'), ('unknown', 'deepseek')]:
            with self.assertRaises(ValueError):
                team_gate.check_role(author, reviewer)

    def test_gemini_delivery_limits(self):
        delivery = dict(self.delivery, author="xiaolongbao", reviewer="codex")
        self.assertTrue(team_gate.check_delivery(**delivery, task_kind="writing")["ok"])
        team = team_gate.load_team()
        team["members"]["xiaolongbao"]["reviewer_families"] = ["gpt"]
        with self.assertRaisesRegex(ValueError, "reviewer family"):
            team_gate.check_delivery(**dict(delivery, reviewer="deepseek"), task_kind="writing", team=team)

    def test_review_error_log(self):
        review = self.delivery["review_file"]
        review.write_text("[ERROR] failed\nPASS")
        with self.assertRaisesRegex(ValueError, "review file appears to be an error log, not a review"):
            team_gate.check_delivery(**self.delivery, task_kind="code")
        review.write_text("PASS\n[ERROR] quoted example")
        self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind="code")["ok"])

    def test_delivery_files(self):
        self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind="code")['ok'])
        for name in ('brief.md', 'thread.md', 'author.log', 'review.md'):
            path = self.root / name
            path.unlink()
            with self.assertRaises(ValueError):
                team_gate.check_delivery(**self.delivery, task_kind="code")
            path.write_text('evidence')
        os.link(self.root / 'author.log', self.root / 'hardlink')
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**{**self.delivery, 'review_file': self.root / 'hardlink'}, task_kind='code')
        (self.root / 'review.md').unlink()
        (self.root / 'review.md').symlink_to(self.root / 'author.log')
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind="code")

    def test_text_delivery_needs_no_web_receipt(self):
        for kind in ('research', 'planning', 'writing', 'doc_review', 'second_opinion'):
            with self.subTest(kind=kind):
                self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind=kind)['ok'])
                self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind=kind, web_receipt='missing')['ok'])

    def test_web_gate(self):
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind='image')
        receipt = self.root / 'receipt.json'
        data = {'task_id': self.root.name, 'frozen_file': str(self.root / 'author.log'), 'frozen_sha256': hashlib.sha256((self.root / 'author.log').read_bytes()).hexdigest(), 'evidence_file': str(self.root / 'review.md'), 'channel': 'google_flow', 'author_family': 'gpt'}
        receipt.write_text(json.dumps(data))
        self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))['ok'])
        self.assertTrue(team_gate.check_delivery(**{**self.delivery, 'task_dir': self.root / '.'}, task_kind='image', web_receipt=str(receipt))['ok'])
        alias = self.root.parent / (self.root.name + '-alias')
        alias.symlink_to(self.root, target_is_directory=True)
        self.addCleanup(alias.unlink)
        self.assertTrue(team_gate.check_delivery(**{**self.delivery, 'task_dir': alias}, task_kind='image', web_receipt=str(receipt))['ok'])
        for channel in ('google_flow', 'chatgpt_web'):
            receipt.write_text(json.dumps({**data, 'channel': channel}))
            with self.subTest(channel=channel):
                self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))['ok'])
        for kind in ("image", "video"):
            receipt.write_text(json.dumps({**data, "author_family": "gemini"}))
            with self.assertRaises(ValueError):
                team_gate.check_delivery(**{**self.delivery, "author": "gemini_web", "reviewer": "ds"},
                                         task_kind=kind, web_receipt=str(receipt))
        for change in ({'channel': 'gemini_web'}, {'channel': 'gemini_web_a'}, {'channel': 'gemini_web_b'},
                       {'task_id': 'old-task'}, {'frozen_file': str(self.root / 'review.md')},
                       {'frozen_sha256': '0' * 64}, {'author_family': 'other'}):
            receipt.write_text(json.dumps({**data, **change}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind='typo')

    def test_local_qwen_delivery_evidence_and_cli(self):
        receipt = self.root / 'receipt.json'
        receipt.write_text(json.dumps({'task_id': self.root.name, 'frozen_file': str(self.root / 'author.log'),
            'frozen_sha256': hashlib.sha256((self.root / 'author.log').read_bytes()).hexdigest(),
            'evidence_file': str(self.root / 'review.md'), 'channel': 'local_qwen_image', 'author_family': 'gpt'}))
        flow, chat = self.root / 'flow.json', self.root / 'chat.json'
        for path, pool in ((flow, 'google_flow'), (chat, 'chatgpt_web')):
            path.write_text(json.dumps({'pool': pool, 'status': 'unavailable', 'checked_at': 'now',
                                        'evidence': str(self.root / 'review.md')}))
        base = dict(**self.delivery, web_receipt=receipt)
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**base, task_kind='video', google_flow_evidence=flow, chatgpt_web_evidence=chat)
        for kwargs in ({}, {'google_flow_evidence': flow}, {'chatgpt_web_evidence': chat},
                       {'google_flow_evidence': chat, 'chatgpt_web_evidence': flow},
                       {'google_flow_evidence': flow, 'chatgpt_web_evidence': chat, 'fallback_reason': 'auth_or_captcha'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                team_gate.check_delivery(**base, task_kind='image', **kwargs)
        self.assertTrue(team_gate.check_delivery(**base, task_kind='image', google_flow_evidence=flow, chatgpt_web_evidence=chat)['ok'])
        args = ['check-delivery', '--author', 'codex', '--reviewer', 'deepseek', '--task-dir', str(self.root),
                '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md'),
                '--task-kind', 'image', '--web-receipt', str(receipt)]
        for extra, expected in (([], 1), (['--google-flow-evidence', str(flow)], 1),
                                (['--google-flow-evidence', str(flow), '--chatgpt-web-evidence', str(chat)], 0)):
            with self.subTest(extra=extra), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(gate_main(args + extra), expected)

                review = ['check-review', '--task-kind', 'image', '--author-family', 'gpt',
                          '--reviewer-family', 'deepseek', '--web-receipt', str(receipt)]
                self.assertEqual(gate_main(review + extra), expected)
        from cowork import mcp_server
        params = dict(task_kind='image', author_family='gpt', reviewer_family='deepseek', web_receipt_path=str(receipt))
        self.assertEqual(mcp_server.check_review(**params)['severity'], 'S2')
        self.assertTrue(mcp_server.check_review(**params, google_flow_evidence=str(flow),
                                                chatgpt_web_evidence=str(chat))['ok'])

    def test_delivery_requires_kind(self):
        for kind in (None, '', ' ', 42):
            with self.assertRaises(ValueError):
                team_gate.check_delivery(**self.delivery, task_kind=kind)
        with self.assertRaises(TypeError):
            team_gate.check_delivery(**self.delivery)

    def test_task_kind_config_matches_gate(self):
        from cowork import gate
        team = team_gate.load_team()
        self.assertEqual({kind for kinds in team['task_kinds'].values() for kind in kinds}, set(gate.KINDS))

    def test_pm_override_cli(self):
        for command in ('check-role', 'check-delivery'):
            args = [command, '--author', 'antigravity', '--reviewer', 'deepseek', '--pm', 'codex']
            if command == 'check-delivery':
                args += ['--task-kind', 'code', '--task-dir', str(self.root), '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md')]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = gate_main(args)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')
        with self.assertRaisesRegex(ValueError, 'pm does not match active PM'):
            team_gate.check_role('antigravity', 'deepseek', pm='codex')
        delivery = dict(self.delivery, author='antigravity', task_kind='code', pm='codex')
        with self.assertRaisesRegex(ValueError, 'pm does not match active PM'):
            team_gate.check_delivery(**delivery)
        with mock.patch.dict(os.environ, COWORK_ACTIVE_PM='codex'):
            res = team_gate.check_role('antigravity', 'deepseek', pm='codex')
            self.assertTrue(team_gate.check_delivery(**delivery)['ok'])
        self.assertTrue(res['ok'])
        self.assertEqual(res['pm'], 'codex')
        with self.assertRaises(ValueError):
            team_gate.check_role('claude', 'deepseek', pm='unknown_pm')

    def test_delivery_all_file_pairs_are_distinct(self):
        names = ('brief.md', 'thread.md', 'author.log', 'review.md')
        for i, first in enumerate(names):
            for second in names[i + 1:]:
                with self.subTest(first=first, second=second):
                    target = self.root / second
                    target.unlink()
                    os.link(self.root / first, target)
                    try:
                        with contextlib.redirect_stdout(io.StringIO()) as out:
                            code = team_gate.main(['check-delivery', '--task-kind', 'code', '--author', 'codex', '--reviewer', 'deepseek', '--task-dir', str(self.root), '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md')])
                        self.assertEqual(code, 1)
                        self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')
                    finally:
                        target.unlink()
                        target.write_text('evidence', encoding='utf-8')

    def test_delivery_platform_cli(self):
        receipt = self.root / 'receipt.json'
        receipt.write_text(json.dumps({'task_id': self.root.name, 'frozen_file': str(self.root / 'author.log'), 'frozen_sha256': hashlib.sha256((self.root / 'author.log').read_bytes()).hexdigest(), 'evidence_file': str(self.root / 'review.md'), 'channel': 'chatgpt_web', 'author_family': 'gpt'}))
        args = ['check-delivery', '--author', 'codex', '--reviewer', 'deepseek', '--task-dir', str(self.root), '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md'), '--task-kind', 'image', '--web-receipt', str(receipt)]
        for platform, expected in ((None, 0), ('generic', 0), ('invalid', 1)):
            with self.subTest(platform=platform):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = gate_main(args + (['--platform', platform] if platform else []))
                self.assertEqual(code, expected, out.getvalue())
                self.assertEqual(json.loads(out.getvalue())['ok'], expected == 0)
                if expected:
                    self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')

    def test_cli_s2_in_process(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = team_gate.main(['check-role', '--author', 'codex', '--reviewer', 'claude'])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')

    def test_manage_status_json(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(manage.main(['status', '--json']), 0)
        self.assertGreater(json.loads(out.getvalue())['member_count'], 0)

    def test_manage_check_json(self):
        from cowork import cli
        fake = unittest.TestResult()
        fake.testsRun = 1
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = fake
            self.assertEqual(manage.main(['check', '--json']), 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['tests']['runner'], 'unittest')
        self.assertEqual(payload['tests']['returncode'], 0)
        self.assertEqual(payload['tests']['output'], '')
        self.assertIsInstance(payload['duration_ms'], float)
        self.assertGreaterEqual(payload['duration_ms'], 0)
        self.assertEqual(runner_type.call_args.kwargs['verbosity'], 2)

    def test_manage_check_json_failure(self):
        from cowork import cli
        fake = unittest.TestResult()
        fake.testsRun = 1
        fake.failures.append((unittest.FunctionTestCase(lambda: None), 'failure'))
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = fake
            self.assertEqual(manage.main(['check', '--json']), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['tests']['returncode'], 1)

    def test_manage_check_json_zero_tests_fails(self):
        from cowork import cli
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = unittest.TestResult()
            self.assertEqual(manage.main(['check', '--json']), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['tests']['returncode'], 1)
        self.assertIn('ran 0 tests', payload['tests']['stderr'])

    def test_manage_check_json_skipped_tests_fail(self):
        from cowork import cli
        fake = unittest.TestResult()
        fake.testsRun = 1
        fake.skipped.append((unittest.FunctionTestCase(lambda: None), 'skipped'))
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = fake
            self.assertEqual(manage.main(['check', '--json']), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['tests']['skipped'], 1)
        self.assertEqual(payload['tests']['returncode'], 1)
        self.assertIn('skipped tests are forbidden', payload['tests']['stderr'])


if __name__ == '__main__':
    unittest.main()
