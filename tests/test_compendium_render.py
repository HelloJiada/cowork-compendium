import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import render_compendium_html as report


class CompendiumTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('COWORK_ACTIVE_PM', None)
        self.team = report.load_team()
        self.guide = report.load_guide()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.quota = Path(tmp.name) / 'quota_cooldowns.json'
        patcher = patch.object(report, 'QUOTA_PATH', self.quota)
        patcher.start()
        self.addCleanup(patcher.stop)

    def render(self, state=None):
        return report.render_html(self.team, self.guide, state or {}, generated='2026-12-19 10:00:00')

    def test_offline_page(self):
        page = self.render()
        self.assertEqual(re.findall('src="assets/members/(.*?).svg"', page), list(report.ORDER))
        self.assertEqual(page.count('aria-controls="shared" aria-expanded="false"'), 5)
        self.assertEqual(page.count('<details>'), 3)
        self.assertEqual(page.count('role="tab"'), 13)
        self.assertEqual(page.count('role="tabpanel"'), 13)
        self.assertEqual(page.count('aria-selected="true"'), 3)
        self.assertEqual(page.count('<template>flowchart TD'), 5)
        self.assertEqual(page.count('data-zoom="0"'), 5)
        self.assertIn('../tools/vendor/mermaid.min.js', page)
        self.assertTrue((report.ROOT / 'tools/vendor/mermaid.min.js').is_file())
        self.assertIn('read_codex_review', page)
        for path in (report.ROOT / '.agents/skills').glob('*/SKILL.md'):
            self.assertIn(path.parent.name, page)
        for private in ('/Users/', '/usr/local/', '@163.com', '<svg', 'https://', 'session_id'):
            self.assertNotIn(private, page)

    def test_flow_branches(self):
        page = self.render()
        graphs = [html.unescape(s) for s in re.findall('<template>(.*?)</template>', page, re.S)]
        expected = [
            ('单兵执行', '核对失败原因再换方法或换人', '同一假设连修两次', 'pm reject', 'gate check-delivery'),
            ('一次性派单', '小笼包必传 task_id', 'fresh_session=True', 'Codex / Claude / 小笼包 / 大豆包',
             '按最后使用时间保留 14 天（派单结果缓存 7 天）', '超时或其他失败'),
            ('Google Flow', '直接选择 ChatGPT Web', '不可从 Google Flow 自动降级', '视频禁止降级',
             '认证或人工验证', '本地脚本', '团队态由小笼包主写 + 跨家族复核'),
            ('克劳德', '可乐', '大豆包', '小笼包', '大米饭', '固定 deepseek-reasoner', '拒绝无效覆盖',
             '按验收账本自动升降一档（小笼包小说创作固定不自适应）', '交互式续接保留原会话模型/深度（Pi 小说除外）'),
            ('当前会话绑定统计', '冷启动与续接用量', '可比用量、耗时与验收记录才是收益证据'),
        ]
        self.assertEqual(len(graphs), len(expected))
        for graph, terms in zip(graphs, expected):
            for term in terms:
                self.assertIn(term, graph)
            self.assertIn('-->|', graph)
        self.assertNotIn('已审两轮', graphs[0])
        self.assertIn('Gemini.app / Pi 入口小笼包可兼任主写，仍须跨家族只读复核', page)
        self.assertNotIn('只重建一次', graphs[1])
        self.assertIn('预设值', page)
        self.assertNotIn('小笼包两轮回取暗号', graphs[4])
        self.assertNotIn('其他渠道', graphs[4])
        tools_cli = page.split('id="tools-1"', 1)[1].split('id="tools-2"', 1)[0]
        for subcmd in ('pm', 'status', 'guide', 'doctor', 'check', 'git-preflight',
                       'taxonomy', 'budget', 'route', 'terminals',
                       'pack-context', 'sessions', 'gate', 'quota', 'lock'):
            self.assertIn(subcmd, tools_cli)
        adv_guide = page.split('id="advanced-1"', 1)[1].split('id="advanced-2"', 1)[0]
        self.assertIn('切换主会话时重新声明，按最后使用时间保留 14 天（结果缓存 7 天）', adv_guide)

    def test_entry_review_and_alias(self):
        state = {'active_main': {'main_cli': 'pi', 'main_session_id': 'secret-main'}, 'bindings': {}}
        for i, session in enumerate(('secret-main', 'secret-other')):
            state['bindings'][str(i)] = {'worker': 'codex_ro', 'main_cli': 'pi', 'main_session_id': session,
                                         'project_root': 'secret-project', 'last_error': 'secret-error', 'turns': i+1}
        expected = [
            mid for mid in self.team['review_candidates']
            if mid != 'deepseek'
            and self.team['members'][mid].get('paused') is not True
            and self.team['members'][mid]['family'] != self.team['members']['xiaolongbao']['family']
        ]
        self.team['members']['deepseek']['paused'] = True
        self.assertEqual(report.review_pool(self.team, 'xiaolongbao'), expected)
        single_page = self.render(state)
        xlb_panel = single_page.split('aria-labelledby="card-xiaolongbao">', 1)[1].split('</article>', 1)[0]
        if len(expected) == 1:
            only_name = report.name(self.team['members'][expected[0]])
            self.assertIn(f'{only_name} 跨家族只读复核', xlb_panel)
            self.assertNotIn('任选一人', xlb_panel)
        self.team['members']['deepseek'].pop('paused', None)
        multi_page = self.render(state)
        xlb_multi = multi_page.split('aria-labelledby="card-xiaolongbao">', 1)[1].split('</article>', 1)[0]
        self.assertIn('任选一人跨家族只读复核', xlb_multi)
        self.team['members']['deepseek']['paused'] = True
        self.team['members']['xiaolongbao']['reviewer_families'] = ['deepseek']
        self.assertEqual(report.review_pool(self.team, 'xiaolongbao'), [])
        page = self.render(state)
        self.assertIn('Pi CLI · 小笼包 担任 PM', page)
        self.assertIn('当前 PM 兼任主写', page)
        self.assertIn('当前 1 / 累计 2 条 · 3 轮', page)
        self.assertNotIn('secret-', page)
        raw = json.loads(html.unescape(page.split('<pre>')[1].split('</pre>')[0]))
        self.assertEqual(raw['bindings'], {'current': 1, 'total': 2, 'turns': 3})
        with patch.dict(os.environ, COWORK_ACTIVE_PM='codex'):
            self.assertNotIn('当前 PM 兼任主写', self.render(state))

    def test_model_groups_and_escaping(self):
        cli = self.team['members']['xiaolongbao']['cli']
        self.assertEqual(report.task_groups(cli).count('<strong>'), 2)
        cli['model_by_task_kind']['code'] = 'dynamic-model'
        self.team['members']['codex']['name'] = '<x>'
        page = self.render()
        self.assertIn('dynamic-model</strong>', page)
        self.assertIn('&lt;x&gt;', page)
        self.assertNotIn('<x>', page)

    def test_claude_routing_and_profiles(self):
        cli = self.team['members']['claude']['cli']
        profiles = cli['task_profiles']
        self.assertEqual(len(profiles), 24)
        page = self.render()
        for section in (page.split('aria-labelledby="card-claude">')[1].split('</article>')[0],
                        page.split('id="advanced-0"')[1].split('id="advanced-1"')[0]):
            for text in ('手选，推荐 gpt-5-pro[1M] · high', '非 PM 默认',
                         f'{cli["default_model"]} · medium', 'low / medium / high / xhigh / max',
                         '接单非默认', '本地执行，不调用模型', '<details class="profiles">',
                         *cli['model_roles'].values(), *cli['long_context_models'].values()):
                self.assertIn(text, section)
            for key, profile in profiles.items():
                self.assertIn(f'{html.escape(profile["label"])}<small>{key}</small>', section)
                if profile['model']:
                    self.assertIn(f'{profile["model"]} · {profile["effort"]}', section)
        cli['pm_recommendation']['model'] = '<changed>'
        profiles['local']['label'] = '<local>'
        changed = self.render()
        self.assertEqual(changed.count('手选，推荐 &lt;changed&gt;'), 2)
        self.assertEqual(changed.count('&lt;local&gt;<small>local'), 2)

    def test_five_worker_budgets(self):
        page = self.render()
        self.assertEqual(page.count('<details class="profiles">'), 10)
        self.assertIn('gemini-flash · 不支持独立思考参数', page)
        self.assertIn('固定模型 deepseek-reasoner', page)
        self.assertIn('无可信授权，中台拒绝', page)
        for mid in report.ORDER:
            cli = self.team['members'][mid]['cli']
            card = page.split(f'aria-labelledby="card-{mid}">')[1].split('</article>')[0]
            self.assertIn(' / '.join(cli['worker_effort_levels']), card)
            self.assertIn('非 PM 自动最高 high', card)
            self.assertEqual(len(cli['task_profiles']), 24)
            for key, item in cli['task_profiles'].items():
                self.assertIn(f'<small>{key}</small>', card)
                if item['effort']:
                    self.assertIn(item['effort'], cli['worker_effort_levels'])
                    self.assertIn(f'{item["model"]} · {item["effort"]}', card)

    def test_member_cooldown_status_and_expiry(self):
        self.team['members']['claude']['paused'] = True
        for mid in ('codex', 'antigravity', 'xiaolongbao', 'deepseek'):
            self.team['members'][mid].pop('paused', None)
        self.quota.write_text(json.dumps({'cooldowns': {
            'codex': {'reset_at': '2026-12-23T09:49:00+08:00', 'reason': 'OpenAI usage limit reached'},
            'antigravity': {'reset_at': '2026-12-21T14:37:42+08:00', 'reason': 'AGY quota reached'},
            'xiaolongbao': {'reset_at': '2026-01-01T00:00:00+08:00', 'reason': 'expired'},
        }}), encoding='utf-8')
        now = datetime.fromisoformat('2026-12-20T00:00:00+08:00')
        page = report.render_html(self.team, self.guide, {}, generated='2026-12-20 10:00:00', now=now)
        for mid, expected in (
            ('claude', '已暂停'), ('codex', '冷却中'), ('antigravity', '冷却中'),
            ('xiaolongbao', '已启用'), ('deepseek', '已启用'),
        ):
            card = page.split(f'id="card-{mid}"', 1)[1].split('</button>', 1)[0]
            self.assertRegex(card, rf'<span class="seal"[^>]*>{expected}</span>')
            self.assertIn(f'<dt>状态</dt><dd>', page.split(f'aria-labelledby="card-{mid}">', 1)[1])
        codex_card = page.split('id="card-codex"', 1)[1].split('</button>', 1)[0]
        self.assertIn('class="cool"', codex_card)
        self.assertIn('冷却至 12-23 09:49', codex_card)
        antigravity_card = page.split('id="card-antigravity"', 1)[1].split('</button>', 1)[0]
        self.assertIn('冷却至 12-21 14:37', antigravity_card)
        panel = page.split('aria-labelledby="card-codex">', 1)[1].split('</article>', 1)[0]
        self.assertIn('额度冷却中，预计 2026-12-23 09:49 恢复', panel)
        self.assertNotIn('OpenAI usage limit reached', page)
        self.assertNotIn('codex', report.review_pool(self.team, 'xiaolongbao', {'codex': {}}))
        self.assertNotIn('expired', page)
        self.assertIn('已启用</span>', page)
        self.quota.write_text('{', encoding='utf-8')
        with self.assertRaises(ValueError):
            report.render_html(self.team, self.guide, {})

    def test_cli_read_only_check_and_preserve_previous(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            output = Path(folder) / 'test.html'
            source = Path(folder) / 'session.json'
            args = ['render', '--out', str(output)]
            with patch.object(report, 'BINDINGS_PATH', source), patch.object(sys, 'argv', args):
                self.assertEqual(report.main(), 0)
                content = output.read_text(encoding='utf-8')
                output.write_text(re.sub('<time>.*?</time>', '<time>2000-01-01 12:00:00</time>', content), encoding='utf-8')
                before = output.stat()
                with patch.object(sys, 'argv', args + ['--check']), patch.object(report, 'atomic_write', side_effect=AssertionError):
                    self.assertEqual(report.main(), 0)
                    self.assertEqual(output.stat().st_mtime_ns, before.st_mtime_ns)
                    output.write_text('old', encoding='utf-8')
                    self.assertNotEqual(report.main(), 0)
                for bad in ('{', '[]', '{"bindings":{"bad":null}}'):
                    source.write_text(bad, encoding='utf-8')
                    self.assertNotEqual(report.main(), 0)
                    self.assertEqual(output.read_text(), 'old')
                source.unlink()
                with patch.object(report.os, 'replace', side_effect=OSError):
                    self.assertNotEqual(report.main(), 0)
                self.assertEqual(output.read_text(), 'old')
                self.assertEqual(list(Path(folder).iterdir()), [output])

    def test_docs_output_uses_local_assets_and_ignores_runtime_state(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / 'docs/index.html'
            output.parent.mkdir()
            for directory in ('assets', 'vendor'):
                (output.parent / directory).symlink_to(report.ROOT / 'docs' / directory)
            args = ['render', '--out', str(output)]
            with (
                patch.object(report, 'ROOT', root),
                patch.object(report, 'tool_rows', return_value=''),
                patch.object(report, 'load_bindings', side_effect=AssertionError),
                patch.object(report, 'load_cooldowns', side_effect=AssertionError),
                patch.dict(os.environ, COWORK_ACTIVE_PM='unknown-member'),
                redirect_stdout(StringIO()),
            ):
                with patch.object(sys, 'argv', args):
                    self.assertEqual(report.main(), 0)
                with patch.object(sys, 'argv', args + ['--check']):
                    self.assertEqual(report.main(), 0)
            page = output.read_text(encoding='utf-8')
            self.assertIn('<script src="vendor/mermaid.min.js">', page)
            self.assertEqual(re.findall(r'src="assets/members/(.*?).svg"', page), list(report.ORDER))
            for member in report.ORDER:
                self.assertTrue((report.ROOT / 'docs/assets/members' / f'{member}.svg').is_file())
            self.assertTrue((report.ROOT / 'docs/vendor/mermaid.min.js').is_file())
            self.assertNotIn('会话记录', page)
            self.assertNotIn('&quot;bindings&quot;', page)
