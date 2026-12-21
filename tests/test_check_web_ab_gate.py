import hashlib
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))
from cowork.cli import gate_main
TEXT_KINDS = ('research', 'planning', 'writing', 'doc_review', 'second_opinion')
WEB_KINDS = ('image', 'video')
CODE_KINDS = ('code', 'script', 'deterministic')


class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.proof = root / 'proof'; self.proof.write_text('proof')
        self.frozen = root / 'frozen'; self.frozen.write_text('frozen')
        self.receipt_data = {'task_id': 'task', 'frozen_file': str(self.frozen), 'frozen_sha256': hashlib.sha256(self.frozen.read_bytes()).hexdigest(), 'evidence_file': str(self.proof), 'channel': 'google_flow', 'author_family': 'Gemini'}
        self.a = root / 'a'; self.a.write_text(json.dumps({'pool': 'A', 'status': 'exhausted', 'checked_at': 'now', 'evidence': str(self.proof)}))
        self.b = root / 'b'; self.b.write_text(json.dumps({'pool': 'B', 'status': 'unavailable', 'checked_at': 'now', 'evidence': str(self.proof)}))
        self.flow = root / 'flow'; self.flow.write_text(json.dumps({'pool': 'google_flow', 'status': 'unavailable', 'checked_at': 'now', 'evidence': str(self.proof)}))
        self.chatgpt = root / 'chatgpt'; self.chatgpt.write_text(json.dumps({'pool': 'chatgpt_web', 'status': 'exhausted', 'checked_at': 'now', 'evidence': str(self.proof)}))
        self.receipt = root / 'receipt'; self.receipt.write_text(json.dumps(self.receipt_data))
        self.empty = root / 'empty'; self.empty.touch()
        self.link = root / 'link'; self.link.symlink_to(self.a)
        self.missing = root / 'missing'
        self.directory = root / 'directory'; self.directory.mkdir()

    def cli(self, *args, ok=True):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = gate_main(list(map(str, args)))
        self.assertEqual(code, 0 if ok else 1, output.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual(result['ok'], ok)
        if not ok:
            self.assertEqual(result['severity'], 'S2')
            self.assertTrue(result['reason'])
        return result

    def dispatch(self, kind, channel, *extra, ok=True):
        return self.cli('check-dispatch', '--task-kind', kind, '--channel', channel, *extra, ok=ok)

    def review(self, kind, author, reviewer, *extra, ok=True):
        return self.cli('check-review', '--task-kind', kind, '--author-family', author, '--reviewer-family', reviewer, *extra, ok=ok)

    def test_code_and_web_first_channels(self):
        for kind in WEB_KINDS:
            self.dispatch(kind, 'gemini_web', ok=False)
        for kind in CODE_KINDS:
            self.dispatch(kind, 'local_cli')
        for kind in (*CODE_KINDS, *TEXT_KINDS, *WEB_KINDS):
            for channel in ('gemini_web_a', 'gemini_web_b'):
                with self.subTest(kind=kind, channel=channel): self.dispatch(kind, channel, ok=False)

    def test_auth_or_captcha_blocks_every_channel(self):
        for kind in (*CODE_KINDS, *TEXT_KINDS, *WEB_KINDS):
            for channel in ('local_cli', 'gemini_web', 'chatgpt_web', 'google_flow', 'local_qwen_image'):
                with self.subTest(kind=kind, channel=channel):
                    result = self.dispatch(kind, channel, '--fallback-reason', 'auth_or_captcha', ok=False)
                    self.assertIn('authentication or captcha', result['reason'])

    def test_text_local_dispatch_needs_no_web_evidence(self):
        for kind in TEXT_KINDS:
            with self.subTest(kind=kind):
                self.dispatch(kind, 'local_cli')
                self.dispatch(kind, 'gemini_web')
                self.dispatch(kind, 'local_cli', '--fallback-reason', 'quota_exhausted')
                self.dispatch(kind, 'local_cli', '--chatgpt-web-evidence', self.missing)
                self.review(kind, 'Gemini', 'Other')
                self.review(kind, 'Gemini', 'Other', '--web-receipt', self.missing)
        self.dispatch('video', 'local_cli', '--fallback-reason', 'quota_exhausted',
                      '--chatgpt-web-evidence', self.chatgpt, ok=False)

    def test_image_fallback_requires_both_provider_evidence(self):
        valid = ('--google-flow-evidence', self.flow, '--chatgpt-web-evidence', self.chatgpt)
        self.dispatch('image', 'local_qwen_image', '--fallback-reason', 'quota_exhausted', *valid)
        self.dispatch('image', 'local_qwen_image', '--fallback-reason', 'auth_or_captcha', *valid, ok=False)
        for flow, chatgpt in ((None, self.chatgpt), (self.flow, None), (self.empty, self.chatgpt),
                              (self.flow, self.empty), (self.link, self.chatgpt), (self.flow, self.link),
                              (self.missing, self.chatgpt), (self.flow, self.directory),
                              (self.chatgpt, self.flow), (self.flow, self.flow)):
            args = ['--fallback-reason', 'quota_exhausted']
            if flow is not None: args.extend(('--google-flow-evidence', flow))
            if chatgpt is not None: args.extend(('--chatgpt-web-evidence', chatgpt))
            with self.subTest(flow=flow, chatgpt=chatgpt):
                self.dispatch('image', 'local_qwen_image', *args, ok=False)

    def test_review(self):
        for kind in CODE_KINDS:
            self.review(kind, 'Gemini', 'Other')
        for kind in WEB_KINDS:
            self.review(kind, 'Gemini', 'Other', '--web-receipt', self.receipt)
            self.review(kind, 'Gemini', 'Other', ok=False)
            self.review(kind, ' Gemini ', 'gEMINI', '--web-receipt', self.a, ok=False)
        for path in (self.empty, self.link, self.missing, self.directory):
            self.review('image', 'A', 'B', '--web-receipt', path, ok=False)
        self.review('code', ' ', 'B', ok=False)
        self.review('code', 'A', ' ', ok=False)
        self.review('code', ' A ', 'a', ok=False)

    def test_video_review_rejects_local_and_auth_fallback(self):
        self.receipt.write_text(json.dumps({**self.receipt_data, 'channel': 'local_qwen_image'}))
        self.review('video', 'Gemini', 'Other', '--web-receipt', self.receipt, ok=False)
        self.review('image', 'Gemini', 'Other', '--web-receipt', self.receipt,
                    '--fallback-reason', 'auth_or_captcha', ok=False)
        from cowork import gate
        with self.assertRaises(ValueError):
            gate.check_review(task_kind='video', author_family='Gemini', reviewer_family='Other',
                              web_receipt_path=self.receipt)

    def test_provider_json_validation(self):
        bad = self.a.parent / 'bad'
        for provider, option, other_option, other in (
            ('google_flow', '--google-flow-evidence', '--chatgpt-web-evidence', self.chatgpt),
            ('chatgpt_web', '--chatgpt-web-evidence', '--google-flow-evidence', self.flow),
        ):
            valid = {'pool': provider, 'status': 'exhausted', 'checked_at': 'now', 'evidence': str(self.proof)}
            for status in ('exhausted', 'unavailable'):
                bad.write_text(json.dumps({**valid, 'status': status}))
                self.dispatch('image', 'local_qwen_image', '--fallback-reason', 'quota_exhausted', option, bad, other_option, other)
            variants = [None, [], {}, {**valid, 'pool': 'A'}, {**valid, 'status': 'ok'},
                        {**valid, 'checked_at': ' '}, {**valid, 'evidence': 1},
                        *[{**valid, 'evidence': str(path)} for path in (self.missing, self.empty, self.link, self.directory)]]
            for value in variants:
                bad.write_text(json.dumps(value))
                with self.subTest(provider=provider, value=value):
                    self.dispatch('image', 'local_qwen_image', '--fallback-reason', 'quota_exhausted', option, bad, other_option, other, ok=False)
            bad.write_text('{')
            self.dispatch('image', 'local_qwen_image', '--fallback-reason', 'quota_exhausted', option, bad, other_option, other, ok=False)

    def test_receipt_json_validation(self):
        valid = {**self.receipt_data, 'author_family': ' Gemini '}
        bad = self.a.parent / 'bad_receipt'
        bad.write_text(json.dumps(valid))
        for channel in ('google_flow', 'chatgpt_web', 'local_qwen_image'):
            bad.write_text(json.dumps({**valid, 'channel': channel}))
            with self.subTest(channel=channel):
                self.review('image', 'gemini', 'Other', '--web-receipt', bad, ok=channel != 'local_qwen_image')
        variants = [None, [], {}, {**valid, 'task_id': ' '}, {**valid, 'frozen_sha256': 'g' * 64},
                    {**valid, 'frozen_sha256': 'a' * 63}, {**valid, 'channel': 'gemini_web'}, {**valid, 'channel': 'gemini_web_a'},
                    {**valid, 'channel': 'gemini_web_b'},
                    {**valid, 'channel': []}, {**valid, 'author_family': 'Other'}]
        for value in variants:
            bad.write_text(json.dumps(value))
            with self.subTest(value=value):
                self.review('image', 'gemini', 'Other', '--web-receipt', bad, ok=False)
        bad.write_text('{')
        self.review('image', 'gemini', 'Other', '--web-receipt', bad, ok=False)

    def test_receipt_binding_and_file_failures(self):
        base = self.receipt_data
        cases = [{k: v for k, v in base.items() if k != field} for field in ('frozen_file', 'evidence_file')]
        cases += [{**base, 'frozen_file': str(p)} for p in (self.missing, self.empty, self.link, self.directory)]
        cases += [{**base, 'evidence_file': str(p)} for p in (self.missing, self.empty, self.link, self.directory)]
        cases += [{**base, 'frozen_sha256': '0' * 64}]
        for case in cases:
            self.receipt.write_text(json.dumps(case))
            with self.subTest(case=case):
                self.review('image', 'Gemini', 'Other', '--web-receipt', self.receipt, ok=False)
        self.receipt.write_text(json.dumps({**base, 'frozen_sha256': base['frozen_sha256'].upper()}))
        self.review('image', 'Gemini', 'Other', '--web-receipt', self.receipt, '--expected-task-id', ' task ', '--expected-frozen-file', self.frozen)
        for option, value in (('--expected-task-id', 'old'), ('--expected-task-id', '  '), ('--expected-frozen-file', self.proof), ('--expected-frozen-file', self.missing), ('--expected-frozen-file', self.link)):
            with self.subTest(option=option, value=value):
                self.review('image', 'Gemini', 'Other', '--web-receipt', self.receipt, option, value, ok=False)
        hardlink = self.a.parent / 'hardlink'; os.link(self.frozen, hardlink)
        self.review('image', 'Gemini', 'Other', '--web-receipt', self.receipt, '--expected-frozen-file', hardlink)

    def test_dispatch_context_gate(self):
        expected = self.a.parent / 'context.md'
        expected.write_text('context', encoding='utf-8')
        required = ('--require-context-if-exists', expected)
        self.dispatch('code', 'local_cli', *required, ok=False)
        self.dispatch('code', 'local_cli', *required, '--context-file', self.a, ok=False)
        self.dispatch('code', 'local_cli', *required, '--context-file', expected)
        self.dispatch('code', 'local_cli', '--require-context-if-exists', self.missing)
        self.dispatch('code', 'local_cli', '--context-file', expected)
        for path in (self.empty, self.link, self.missing, self.directory):
            with self.subTest(path=path):
                self.dispatch('code', 'local_cli', '--context-file', path, ok=False)
        context_link = self.a.parent / 'context-link'
        context_link.symlink_to(expected)
        self.dispatch('code', 'local_cli', *required, '--context-file', context_link, ok=False)

    def test_empty_context_paths_rejected(self):
        for option in ('--context-file', '--require-context-if-exists'):
            for value in ('', '   '):
                with self.subTest(option=option, value=value):
                    result = self.dispatch('code', 'local_cli', option, value, ok=False)
                    self.assertEqual(result['reason'], 'context path must be nonempty')

    def test_invalid_cli_returns_json(self):
        self.cli('check-dispatch', '--task-kind', 'unknown', '--channel', 'local_cli', ok=False)
        self.cli('check-review', '--task-kind', 'code', '--author-family', 'A', ok=False)

    def test_image_chatgpt_web_priority(self):
        self.dispatch('image', 'chatgpt_web', '--platform', 'generic')
        self.dispatch('image', 'gemini_web_a', '--platform', 'generic', ok=False)
        self.dispatch('image', 'chatgpt_web', '--platform', 'generic', '--fallback-reason', 'auth_or_captcha', ok=False)
        gpt_receipt = self.a.parent / 'gpt_receipt.json'
        gpt_receipt.write_text(json.dumps({**self.receipt_data, 'task_id': 'img-task', 'channel': 'chatgpt_web', 'author_family': 'gpt'}))
        self.review('image', 'gpt', 'gemini', '--platform', 'generic', '--web-receipt', gpt_receipt)
        self.review('image', 'gpt', 'gpt', '--platform', 'generic', '--web-receipt', gpt_receipt, ok=False)


if __name__ == '__main__':
    unittest.main()
