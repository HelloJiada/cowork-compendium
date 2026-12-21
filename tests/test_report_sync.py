import runpy
from datetime import datetime
import json
import sys
from unittest.mock import MagicMock
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import report_sync


class ReportSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.report = self.root / 'reports/compendium-visualization.html'
        self.report.parent.mkdir()
        self.script = self.root / 'tools/render_compendium_html.py'
        self.script.parent.mkdir()
        self.script.write_text('''
import json
from pathlib import Path
paths = ['config/team.json', 'config/guide.json', 'state/sessions/bindings.json']
with open('attempts', 'a') as f:
    f.write('x')
values = [json.loads(Path(p).read_text()) for p in paths]
Path('tmp').write_text(str(values))
Path('tmp').replace('reports/compendium-visualization.html')
''')
        self.inputs = [self.root / p for p in ('config/team.json', 'config/guide.json',
                                               'state/sessions/bindings.json')]
        for path in self.inputs:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('0')

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() > deadline:
                self.fail('report sync timed out')
            time.sleep(0.01)

    def test_initial_changes_and_missing_report(self):
        with report_sync.report_sync(self.root, 0.02):
            values = [0, 0, 0]
            self.wait_for(lambda: self.report.exists() and self.report.read_text() == str(values))
            for i, path in enumerate(self.inputs):
                values[i] = i + 1
                path.write_text(str(values[i]))
                self.wait_for(lambda: self.report.read_text() == str(values))
            self.script.write_text(self.script.read_text().replace('str(values)', "'updated'"))
            self.wait_for(lambda: self.report.read_text() == 'updated')
            self.report.unlink()
            self.wait_for(self.report.exists)

    def test_retries_invalid_input_without_losing_previous_report(self):
        self.report.write_text('previous')
        self.inputs[0].write_text('{')
        attempts = self.root / 'attempts'
        with self.assertLogs(level='WARNING'), report_sync.report_sync(self.root, 0.02):
            self.wait_for(lambda: attempts.exists() and len(attempts.read_text()) >= 2)
            self.assertEqual(self.report.read_text(), 'previous')
            self.inputs[0].write_text('1')
            self.wait_for(lambda: self.report.read_text() == '[1, 0, 0]')

    def test_shutdown_interrupts_running_renderer(self):
        self.script.write_text("import time, pathlib; pathlib.Path('ready').touch(); time.sleep(30)")
        with patch.object(report_sync, '_watch', wraps=report_sync._watch) as watch:
            with report_sync.report_sync(self.root):
                self.wait_for((self.root / 'ready').exists)
            self.assertTrue(watch.call_args.args[1].is_set())

    def test_quota_cooldown_change_triggers_render(self):
        attempts = self.root / 'attempts'
        quota_path = self.root / 'state/quota_cooldowns.json'
        quota_path.parent.mkdir(parents=True, exist_ok=True)
        with report_sync.report_sync(self.root, 0.02):
            self.wait_for(self.report.exists)
            before = len(attempts.read_text())
            quota_path.write_text('{"cooldowns": {}}')
            self.wait_for(lambda: len(attempts.read_text()) > before)

    def test_cooldown_expiry_signal_changes_token(self):
        quota_path = self.root / 'state/quota_cooldowns.json'
        quota_path.parent.mkdir(parents=True, exist_ok=True)
        quota_path.write_text(json.dumps({'cooldowns': {
            'codex': {'reset_at': '2026-12-23T09:49:00+08:00'},
        }}), encoding='utf-8')
        before = report_sync._cooldown_token(
            self.root, now=datetime.fromisoformat('2026-12-23T09:48:00+08:00'),
        )
        after = report_sync._cooldown_token(
            self.root, now=datetime.fromisoformat('2026-12-23T09:50:00+08:00'),
        )
        self.assertEqual(len(before), 1)
        self.assertEqual(after, ())

    def test_template_change_triggers_render(self):
        template = self.root / 'tools/compendium.html'
        attempts = self.root / 'attempts'
        with report_sync.report_sync(self.root, 0.02):
            self.wait_for(self.report.exists)
            before = len(attempts.read_text())
            template.write_text('<p>updated</p>')
            self.wait_for(lambda: len(attempts.read_text()) > before)

    def test_http_only_and_cleanup_on_server_error(self):
        modules = {'mcp.server.mcpserver': MagicMock(), 'mcp.types': MagicMock()}
        with patch.dict(sys.modules, modules), patch.object(report_sync, 'report_sync') as sync:
            namespace = runpy.run_path(str(SRC / 'cowork/mcp_server.py'), run_name='cowork._test_server')
            run, server = namespace['run'], namespace['mcp']
            run([])
            run(['--transport', 'sse'])
            sync.assert_not_called()
            server.run.side_effect = RuntimeError('server exit')
            with self.assertRaises(RuntimeError):
                run(['--transport', 'streamable-http'])
            sync.return_value.__enter__.assert_called_once()
            sync.return_value.__exit__.assert_called_once()
