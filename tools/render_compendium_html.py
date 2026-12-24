#!/usr/bin/env python3
"""Render the offline Co-Work Compendium from local configuration and session records."""
from __future__ import annotations

import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True

import argparse
import ast
import html
import json
import os
import re
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from string import Template
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from cowork.config import load_guide, load_team, resolve_active_pm
from cowork.sessions import DEFAULT_TTL_DAYS, normalize_main_identity
from cowork.taxonomy import TASK_SPECS
from cowork import quota

TEAM_PATH = ROOT / 'config/team.json'
GUIDE_PATH = ROOT / 'config/guide.json'
BINDINGS_PATH = ROOT / 'state/sessions/bindings.json'
QUOTA_PATH = ROOT / 'state/quota_cooldowns.json'
DEFAULT_OUT = ROOT / 'reports/compendium-visualization.html'
TEMPLATE = Path(__file__).with_name('compendium.html')
MERMAID_SCRIPT = 'vendor/mermaid.min.js'
ORDER = ('claude', 'codex', 'agy_worker', 'gemini_pi', 'deepseek', 'aws_quick', 'grok', 'doubao', 'codebuddy')
FAMILY = {
    'gpt': 'GPT', 'gemini': 'Gemini', 'deepseek': 'DeepSeek',
    'aws_quick': 'AWS Quick', 'grok': 'xAI Grok', 'doubao': 'Doubao', 'tencent': 'Tencent',
}
ENTRY = {'claude': 'Claude Code', 'codex': 'Codex CLI', 'agy': 'AGY CLI',
         'antigravity': 'Antigravity App', 'pi': 'Pi CLI', 'gemini.app': 'Gemini.app',
         'chatgpt': 'ChatGPT', 'deepseek': 'DeepSeek', 'ds': 'DS',
         'aws_quick': 'AWS Quick CLI', 'grok': 'Grok CLI',
         'doubao': 'Doubao CLI', 'codebuddy': 'CodeBuddy CLI'}
LEVEL = {'minimal': '极低', 'low': '低', 'medium': '中等', 'high': '高',
         'xhigh': '很高', 'max': '最高', 'off': '关闭'}
TASK = {spec.kind.value: spec.label for spec in TASK_SPECS.values()}
ROLES = {'claude': '拆单、调度、验收与独立复核', 'codex': '代码实现、调试与复核',
         'antigravity': '桌面端 PM 调度、规划与验收',
         'agy_worker': 'AGY 独立执行位（Flash-Lite/Flash/Pro/Ultra 四模型路由）',
         'gemini_pi': '调研、规划、写作与开发',
         'deepseek': '调研和复核只读；代码、脚本过门禁后可写工作区',
         'aws_quick': '跨家族只读复核、规划分析与文档写作',
         'grok': '跨家族只读复核、联网快查与备选代码实现',
         'doubao': '跨家族只读复核、代码实现与轻量脚本',
         'codebuddy': '轻量代码修改、文档整理与多家族复核'}
SKILLS = {'code-first-ops': 'Code-First 协作规范'}
TOOL_GROUPS = {'团队与环境': 'probe_team status doctor',
               '同步派单': 'dispatch_cli dispatch_deepseek',
               '异步任务': 'start_cli_job start_deepseek_job read_job',
               '只读审查': 'start_codex_review read_codex_review',
               '协作门禁': 'check_role check_dispatch check_review check_delivery',
               '监控与额度': 'monitor_runs budget_status recommend_route quota', '浏览器': 'run_ego_browser'}


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def load_cooldowns(now: datetime | None = None) -> dict[str, dict[str, Any]]:
    return quota.list_cooldowns(path=QUOTA_PATH, now=now, prune=False)['active']


def format_reset(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ''
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        return value.strip()
    return parsed.strftime('%Y-%m-%d %H:%M')


def short_reset(value: Any) -> str:
    formatted = format_reset(value)
    return formatted[5:] if len(formatted) == 16 and formatted[4] == '-' else formatted


def member_status(member: dict[str, Any], cooldown: Any) -> tuple[str, str]:
    if member.get('paused') is True:
        reason = member.get('paused_reason')
        detail = '已暂停' + (f'（原因：{reason}）' if isinstance(reason, str) and reason else '')
        return '已暂停', detail
    if isinstance(cooldown, dict) and cooldown:
        reset = format_reset(cooldown.get('reset_at'))
        detail = '额度冷却中' + (f'，预计 {reset} 恢复' if reset else '')
        return '冷却中', detail
    return '已启用', '已启用'


def rows(pairs) -> str:
    return '<dl>' + ''.join(f'<dt>{esc(k)}</dt><dd>{esc(v)}</dd>' for k, v in pairs) + '</dl>'


def name(member):
    return member['name'].removesuffix('·陈')


def channel_owners(members):
    owners = {mid: mid for mid in members}
    for mid, member in members.items():
        for key in [*member.get('aliases', []), *member.get('cli', {}).get('variants', {})]:
            owners.setdefault(key, mid)
    return owners


def identity(record):
    return normalize_main_identity(record.get('main_cli'), record.get('main_session_id'))


def session_summary(state, owners):
    active = state.get('active_main') or {}
    main = identity(active)
    if active.get('claimed_ts', time.time()) < time.time() - DEFAULT_TTL_DAYS * 86400:
        main = None
    current, total, turns = Counter(), Counter(), Counter()
    for record in state.get('bindings', {}).values():
        mid = owners.get(record.get('worker_member')) or owners.get(record.get('worker'))
        if not mid:
            continue
        total[mid] += 1
        turns[mid] += int(record.get('turns') or 0)
        if main and identity(record) == main:
            current[mid] += 1
    return main[0] if main else '', current, total, turns


def review_pool(team, author, cooldowns=()):
    members = team['members']
    source = members[author]
    allowed = source.get('reviewer_families')
    candidates = team.get('review_candidates', ['codex', 'deepseek', 'claude', 'agy_worker'])
    return [mid for mid in dict.fromkeys(candidates) if mid in members and mid != author and mid not in cooldowns
            and not members[mid].get('paused') and members[mid]['family'] != source['family']
            and (allowed is None or members[mid]['family'] in allowed)]


def model_level(cli, task):
    model = cli.get('fixed_model') or cli.get('model_by_task_kind', {}).get(task, cli.get('default_model', '默认模型'))
    level = cli.get('effort_by_task_kind', {}).get(task, cli.get('default_effort', '默认'))
    if any(p['model'] == model and p['effort'] is None for p in cli.get('task_profiles', {}).values()):
        return model, None
    return model, LEVEL.get(level, level)


def task_groups(cli):
    groups = {}
    tasks = dict.fromkeys([*cli.get('model_by_task_kind', {}), *cli.get('effort_by_task_kind', {})])
    for task in tasks or ['默认']:
        groups.setdefault(model_level(cli, task), []).append(TASK.get(task, task))
    return ''.join(f'<p><strong>{esc(model)}</strong> · {esc(level + "思考深度" if level else "不支持独立思考参数")}<br>{esc("、".join(tasks))}</p>'
                   for (model, level), tasks in groups.items())


BUDGET_POLICY = ('非 PM 自动最高 high，且不超过成员接单上限。xhigh 需用户当次同意，max 仅限用户明确指定。'
                 '中台没有可信授权通道，拒绝显式指定高于 high 的档位。')


def route_text(model, effort):
    if model is None:
        return '本地执行，不调用模型'
    return f'{model} · {effort or "不支持独立思考参数"}'


def profile_view(cli):
    profiles = cli['task_profiles']
    items = []
    for key, profile in profiles.items():
        route = route_text(profile['model'], profile['effort'])
        items.append(f'<dt>{esc(profile["label"])}<small>{esc(key)}</small></dt><dd>{esc(route)}</dd>')
    return (f'<details class="profiles"><summary>细分任务 · {len(profiles)} 项</summary>'
            f'<dl>{"".join(items)}</dl></details>')


def routing_view(cli):
    summary = []
    recommendation = cli.get('pm_recommendation')
    if recommendation:
        summary.append(('PM 主会话', f'手选，推荐 {recommendation["model"]} · {recommendation["effort"]}'))
    else:
        summary.append(('PM 主会话', '沿用主会话手选设置'))
    fixed = cli.get('fixed_model')
    summary.append(('非 PM 默认', ('固定模型 ' if fixed else '') + route_text(fixed or cli['default_model'], cli['default_effort'])))
    summary.extend(cli.get('model_roles', {}).items())
    summary.append(('原生深度', ' / '.join(cli['effort_levels'])))
    if cli.get('worker_effort_levels'):
        summary.append(('接单可用', ' / '.join(cli['worker_effort_levels'])))
    summary.append(('深度调整', '按难度选档，风险保底。推理不足在上限内升一档，同一假设失败两次则停止。'))
    for model in dict.fromkeys(p['model'] for p in cli['task_profiles'].values() if p['model'] and not p['effort']):
        summary.append(('参数限制', f'{model} 不支持独立思考参数'))
    summary.append(('额度规则', BUDGET_POLICY))
    if cli.get('long_context_models'):
        summary.append(('扩展上下文', '接单非默认，按需启用：' + '、'.join(cli['long_context_models'].values())))
    return rows(summary) + profile_view(cli)


def command(mid, cli):
    executable = cli.get('executable', mid)
    if mid == 'deepseek':
        fallback = cli.get('fallback_executable')
        if fallback and fallback != executable:
            return f'{fallback}（备用 {executable}）'
        return executable
    args = {'claude': ' -p', 'codex': ' exec', 'antigravity': ' --print', 'agy_worker': ' --print'}.get(mid, '')
    return executable + args


def member_views(team, ids, pm, direct, current, total, cooldowns):
    cards, panels = [], []
    members = team['members']
    for mid in ids:
        member = members[mid]
        if member.get('hidden') is True:
            continue
        cli = member['cli']
        family = FAMILY.get(member['family'], member['family'])
        state, detail = member_status(member, cooldowns.get(mid))
        badges = []
        if state == '冷却中':
            reset = short_reset((cooldowns.get(mid) or {}).get('reset_at'))
            badges.append(f'<span class="cool" title="{esc(detail)}">冷却至 {esc(reset)}</span>')
        if mid == pm:
            badges.append('<span class="pm" aria-label="当前 PM">PM</span>')
        badge = ''.join(badges)
        art = f'<img src="assets/members/{mid}.svg" width="96" height="76" alt="">' if mid in ORDER else '<span></span>'
        cards.append(f'''<button type="button" class="card" id="card-{esc(mid)}" data-member="{esc(mid)}" aria-controls="shared" aria-expanded="false">
<span class="top">{art}<span class="seal" title="{esc(detail)}">{state}</span></span>
<span><strong>{esc(name(member))}</strong><span class="family">{esc(family)}<span class="badges">{badge}</span></span></span></button>''')
        role = ROLES.get(mid, '任务执行')
        if mid == pm:
            role += '。当前 PM 兼任主写' if direct else '。当前 PM 默认不主写'
        protocol = cli.get('session_binding', {}).get('protocol', '不续接')
        pool = [name(members[key]) for key in review_pool(team, mid, cooldowns)]
        if len(pool) == 1:
            review_text = f'{pool[0]} 跨家族只读复核'
        elif pool:
            review_text = f'{"、".join(pool)}，任选一人跨家族只读复核'
        else:
            review_text = '暂无人选'
        info = rows([('状态', detail), ('职责', role), ('CLI', command(mid, cli)),
                     ('会话绑定', f'{protocol} · 当前 {current[mid]} / 累计 {total[mid]} 条'),
                     ('主写时审核', review_text)])
        note = '<p>PM 沿用主会话设置，下列配置仅用于接单。</p>' if mid == pm else ''
        routing = routing_view(cli) if cli.get('task_profiles') else note + task_groups(cli)
        panels.append(f'''<article hidden aria-labelledby="card-{esc(mid)}"><div><h3>{esc(name(member))}</h3>{info}</div>
<div><h3>任务模型与思考深度</h3>{routing}</div></article>''')
    return ''.join(cards), ''.join(panels)


def fold(key, title, tabs):
    buttons, panels = [], []
    for index, (label, content) in enumerate(tabs.items()):
        target = f'{key}-{index}'
        buttons.append(f'<button type="button" role="tab" id="tab-{target}" aria-controls="{target}" '
                       f'aria-selected="{str(not index).lower()}" tabindex="{-1 if index else 0}">{label}</button>')
        panels.append(f'<div role="tabpanel" id="{target}" aria-labelledby="tab-{target}" tabindex="0"'
                      f'{" hidden" if index else ""}>{content}</div>')
    return (f'<details><summary>{title}</summary><div class="inside"><div role="tablist" aria-label="{title}">'
            f'{"".join(buttons)}</div>{"".join(panels)}</div></details>')


def tool_rows():
    # Inspect registrations without importing or starting the MCP server.
    tree = ast.parse((ROOT / 'src/cowork/mcp_server.py').read_text(encoding='utf-8'))
    tools = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == 'tool'
                     for d in node.decorator_list)}
    groups = []
    for label, names in TOOL_GROUPS.items():
        found = [key for key in names.split() if key in tools]
        if found:
            groups.append((label, ' · '.join(found)))
            tools.difference_update(found)
    if tools:
        groups.append(('其他', ' · '.join(sorted(tools))))
    return rows(groups)


def tools_view(team, ids, cooldowns):
    web, commands = [], []
    routes = team.get('channel_routing', {})
    for mid, member in team['members'].items():
        if mid in ids or member.get('hidden') is True or member.get('cli') or (mid == 'antigravity' and not member.get('web')):
            continue
        uses = [TASK.get(task, task) + ('首选' if sequence[0] == mid else '可选')
                for task, sequence in routes.items() if mid in sequence]
        status, detail = member_status(member, cooldowns.get(mid))
        label_text = detail if status == '冷却中' else status
        parts = [FAMILY.get(member['family'], member['family']), label_text, *uses]
        web_cfg = member.get('web')
        if isinstance(web_cfg, dict) and web_cfg.get('default_model'):
            cap = (web_cfg.get('worker_effort_levels') or [''])[ -1 ]
            fast_txt = 'Fast 开' if web_cfg.get('fast_mode') else 'Fast 关'
            parts.append(
                f"默认 {web_cfg['default_model']} · {web_cfg.get('default_effort', '')}"
                + (f"（自动最高 {cap} · {fast_txt}）" if cap else f"（{fast_txt}）")
            )
        web.append((name(member), ' · '.join(parts)))
    for mid in ids:
        member = team['members'][mid]
        cli = member['cli']
        commands.append((name(member), ' · '.join([command(mid, cli), *cli.get('variants', {})])))
    commands.extend([('浏览器', 'ego-browser'),
                     ('manage.py', 'status · guide · doctor · check · git-preflight · taxonomy · budget · route · terminals'),
                     ('协作', 'pm · pack-context · sessions · gate · quota'),
                     ('运行管理', 'monitor 查看进度 · resume 接管原生会话 · cleanup --dry-run 预览过期记录清理'),
                     ('任务记录', 'pm export-thread 导出任务与验收记录 · route --report 查看首过率与每项交付的净输入成本')])
    skills = sorted(p.parent.name for p in (ROOT / '.agents/skills').glob('*/SKILL.md'))
    return fold('tools', '工具与渠道', {
        '网页渠道': rows(web) + '<p>图片和视频禁止降级。遇到认证或人工验证，停止并报告。</p>',
        '命令行': rows(commands) + '<p>DeepSeek默认只读，deepseek_rw 仅限通过门禁的代码和脚本任务。</p>',
        '中台工具': tool_rows(), '项目技能': rows((SKILLS.get(key, '项目技能'), key) for key in skills)})


def label(text):
    # Quotes, HTML and directives from configuration must not become diagram syntax.
    return re.sub(r'[^\w .·、，：/（）+\[\]-]', ' ', str(text)).strip() or '未配置'


def flow(source, note, extra=''):
    diagram = 'flowchart TD\n' + source.strip() + '\nclassDef mark fill:#fff,stroke:#ac4539,color:#ac4539,stroke-width:1.6px;'
    return f'''<div class="chart"><div class="controls"><span>{esc(note)}</span>
<button type="button" aria-label="缩小" data-zoom="-1">−</button><output>100%</output>
<button type="button" aria-label="放大" data-zoom="1">＋</button><button type="button" data-zoom="0">复位</button></div>
<div class="canvas" tabindex="0"><div class="drawing"></div></div><template>{esc(diagram)}</template></div>{extra}'''


def collaboration(team, pm, direct):
    leader = label(name(team['members'][pm])) if pm in team['members'] else '当前主会话 PM'
    role = '主会话直接主写' if direct else '分派一名主写'
    return flow(f'''
    request([收到需求]) --> clear{{目标和验收明确吗？}}
    clear -->|否| ask[澄清一个问题] --> clear
    clear -->|是| scope{{需拍板吗？}}
    scope -->|完整需求、跨模块或改价| confirm[等待确认] --> simple
    scope -->|否| simple{{步骤确定、低返工且无外部影响？}}
    simple -->|是| solo[单兵执行] --> verify
    simple -->|否| team[团队协作：查可用性、声明主会话]
    team --> card["{leader} 拆一张任务卡"] --> gate{{人员与门禁通过？}}
    gate -->|否| block[报告阻塞，确认处理]:::mark --> gate
    gate -->|是| work["{role}"] --> done{{执行成功？}}
    done -->|否| swap{{有其他可用成员？}}
    swap -->|有| replace[核对失败原因再换方法或换人] --> gate
    swap -->|无| backup[凭授权和证据核验 PM 兜底资格] --> approved{{允许接手？}}
    approved -->|否| block
    approved -->|是| rescue[记录角色切换并执行] --> review
    done -->|是| review[排除本人、同家族和不可用成员]
    review --> audit[任选一人跨家族只读复核] --> pass{{审核通过？}}
    pass -->|否| limit{{同一假设连修两次？}}
    limit -->|否| fix["pm reject（绑定 task_id 与 attempt_id）返修，原负责人修复并复跑"] --> audit
    limit -->|是| stop[停止返工，复查前提]:::mark
    pass -->|是| verify[PM 核对产物、测试与机检证据]
    verify --> accepted{{验收通过？}}
    accepted -->|否| returnWork["pm reject（绑定 task_id 与 attempt_id）退回补证或修复"] --> changed{{改动团队产物？}}
    changed -->|是| limit
    changed -->|否| verify
    accepted -->|是| deliveryGate["gate check-delivery 校验交付门禁与 attempt-id"] --> deliver([一次交付：结论、证据、未覆盖]):::mark
    ''', '任务卡写清目标、边界、产物、验收、停止条件和负责人。用 pm board 核对进度和返工成本。交付须提供 brief.md、作者日志和复核文件，可用 pm export-thread 导出可选的 thread.md。同一文件一人写，PM 不自调 CLI。Gemini.app / Pi 入口Gemini Pi可兼任主写，仍须跨家族只读复核。')


def session_flow():
    return flow(f'''
    start([首次派单或切换主会话]) --> claim[声明入口和主会话标识]
    claim --> valid{{声明完整吗？}}
    valid -->|缺一项| reject[拒绝派单，补全声明]:::mark --> claim
    valid -->|未提供| active{{有活动主会话？}}
    active -->|无| once[一次性派单，不保存绑定]
    active -->|有| protocol
    valid -->|完整| protocol{{成员支持续接？}}
    protocol -->|否| once
    protocol -->|是| taskBranch{{"按 task_id 续接？（Gemini Pi必传 task_id）"}}
    taskBranch -->|Gemini Pi缺 task_id| missingTask[Gemini Pi必传 task_id，拒绝派单]:::mark
    taskBranch -->|"换 task_id 或显式 fresh_session=True"| create[新建会话，获取标识]
    taskBranch -->|"同 task_id 续接"| key[按主会话、项目、成员、读写模式与 task_id 分槽]
    key --> bound{{已有原任务会话？}}
    bound -->|无| create
    bound -->|有| resume[原生续接] --> result{{续接结果？}}
    result -->|成功| reuse[复用原会话] --> store
    result -->|超时或其他失败| failed["同任务续接失败保留原会话并报错（覆盖 Codex / Claude / Gemini Pi / Antigravity会话标识）；换 task_id 或显式 fresh_session=True 才新建"]:::mark --> report
    create --> ok{{执行成功？}}
    ok -->|是| store[保存绑定与用量] --> report[返回执行结果]
    ok -->|否| failed
    report --> switchMain{{下次切换主会话？}}
    switchMain -->|不切换| taskBranch
    switchMain -->|切换| rest["旧绑定休眠，按最后使用时间保留 {DEFAULT_TTL_DAYS} 天"] --> claim
    ''', f'同一绑定串行执行。Gemini Pi必传 task_id；同任务续接失败保留原会话并报错，换 task_id 或显式 fresh_session=True 才新建。按最后使用时间保留 {DEFAULT_TTL_DAYS} 天。Gemini Pi和Antigravity在派单结果末尾附会话标识。')


def route_flow(team, owners):
    routes = team.get('channel_routing', {})
    members = team['members']

    def channel(key):
        if key == 'local_script':
            return '本地脚本'
        member = members.get(owners.get(key))
        return label(name(member) if member else key)

    def is_visible_channel(key):
        if key == 'local_script':
            return True
        member = members.get(owners.get(key))
        return not (isinstance(member, dict) and member.get('hidden') is True)

    lines = ['task([收到任务]) --> kind{任务类别？}']
    groups = {}
    for task, channels in routes.items():
        if task not in ('image', 'video'):
            visible = tuple(ch for ch in channels if is_visible_channel(ch))
            if visible:
                groups.setdefault(visible, []).append(task)
    for i, (channels, tasks) in enumerate(groups.items()):
        title = label('、'.join(TASK.get(t, t) for t in tasks))
        choices = '或'.join(map(channel, channels))
        lines.append(f'kind --> group{i}["{title}"] --> route{i}["{choices}"]')
        if any(t in ('doc_review', 'second_opinion') for t in tasks):
            lines.append(f'route{i} --> readOnly[只读渠道，另按作者家族筛选审核人] --> checkGate')
        elif channels != ('local_script',):
            lines.append(f'route{i} --> checkGate')
        else:
            lines.append(f'route{i} --> verify')
    for task in ('image', 'video'):
        channels = routes.get(task, [])
        if not channels:
            continue
        lines.append(f'kind -->|{TASK[task]}| {task}Role["团队态由Gemini Pi主写 + 跨家族复核"] --> {task}["首选 {channel(channels[0])}"] --> media')
        others = '、'.join(map(channel, channels[1:]))
        if others:
            lines.append(f'{task}Role -->|直接选择| {task}Direct["直接选择 {others}"] --> media')
            lines.append(f'{task} -.-> conflict{task}["不可从 {channel(channels[0])} 自动降级至 {others}"]:::mark')
    lines.extend(['media{网页渠道状态？}', 'media -->|可用| checkGate',
                  'media -->|认证或人工验证| halt[停止并报告]:::mark',
                  'media -->|不可用| forbid[图片和视频禁止降级]:::mark --> halt',
                  'checkGate{可用性和门禁通过？}', 'checkGate -->|否| halt',
                  'checkGate -->|是| execute[执行任务] --> verify[核对结果]'])
    return flow('\n'.join(lines), '审核渠道不是审核顺位。长任务优先异步派单。')


def model_flow(team):
    members = team['members']
    lines = ['start([确定任务类型]) --> isPm{PM 主会话？}',
             'isPm -->|是| keep[沿用主会话模型和思考深度]:::mark',
             'isPm -->|否| interactive{交互式续接已有会话？}',
             'interactive -->|是（长篇叙事任务除外）| keepInteractive["交互式续接保留原会话模型/深度（长篇叙事任务除外）"] --> run',
             'interactive -->|否，或 Pi 小说| worker{接单成员？}']
    rules = []
    for i, mid in enumerate(dict.fromkeys([*ORDER, *members])):
        member = members.get(mid, {})
        cli = member.get('cli')
        if not cli or member.get('hidden') is True:
            continue
        title = label(name(member))
        model, level = model_level(cli, '')
        fixed = bool(cli.get('fixed_model'))
        mode = '固定' if fixed else '默认'
        lines.append(f'worker --> person{i}["{title}"] --> model{i}["{mode} {label(route_text(model, level))}"]')
        lines.append(f'model{i} --> ' + ('fixed[只调整思考深度]' if fixed else 'dynamic[按模型能力匹配深度]'))
        rules.append(f'<div><h3>{esc(title)}</h3>{task_groups(cli)}</div>')
    lines.extend(['fixed --> custom', 'dynamic --> custom', 'custom{指定了覆盖值？}',
                  'custom -->|是| allowed{在允许范围内？}', 'allowed -->|否| deny[拒绝无效覆盖]:::mark',
                  'allowed -->|是| override[指定项优先，其他项按任务匹配] --> matchTask',
                  'custom -->|否| matchTask{未指定项有任务规则？}',
                  'matchTask -->|有| routed[采用任务预设配置]', 'matchTask -->|无| fallback[沿用成员默认预设]',
                  'routed --> diagnosis["验收历史仅用于只读诊断"]',
                  'fallback --> diagnosis',
                  'diagnosis --> budget[自动最高 high 且不超过成员上限]',
                  'budget --> autoModel{gemini-flash？}', 'autoModel -->|是| omit[不传独立思考参数] --> run',
                  'autoModel -->|否| run([按最终配置执行])', 'allowed -->|显式 xhigh 或 max| blocked[无可信授权，中台拒绝]:::mark'])
    return flow('\n'.join(lines),
                BUDGET_POLICY + '图下表格为各成员常规任务预设值；验收历史仅用于只读诊断，交互式续接保留原会话模型/深度（长篇叙事任务除外）。细分任务见成员详情。',
                '<div class="model-rules">' + ''.join(rules) + '</div>')


def value_flow(current=None, total=None, turns=None):
    cur_cnt = sum((current or {}).values())
    tot_cnt = sum((total or {}).values())
    turn_cnt = sum((turns or {}).values())
    stat_label = f'当前会话绑定统计：当前 {cur_cnt} / 累计 {tot_cnt} 条 · {turn_cnt} 轮'
    return flow(f'''
    cold[重复读取上下文] --> resume[绑定会话，原生续接] --> evidence
    mixed[会话混用或重复调用] --> isolate[分槽隔离，禁止 PM 自调] --> evidence
    drift[选错渠道或反复返工] --> route[按任务匹配模型与深度] --> review[单人主写、跨家族复核、交付机检] --> evidence
    longText[全仓扫描或回传过长] --> clip[裁剪上下文，限制回复长度] --> save[长输出落盘，只回摘要] --> evidence
    evidence{{有哪些证据？}}
    evidence -->|会话绑定统计| stats["{stat_label}"] --> proven[仅反映绑定与续接规模]
    evidence -->|消耗与质量| baseline[同任务对比冷启动与续接用量] --> quality[核对质量和耗时]
    evidence -->|验收记录| ledger["route --report 汇总任务首过率、返修轮次和净输入"] --> quality
    proven --> boundary[可比用量、耗时与验收记录才是收益证据，不承诺节省比例]:::mark
    quality --> boundary
    ''', '会话复用不等于节省用量。可比用量、耗时与验收记录才是收益证据。')


def mechanisms(team, owners, pm, direct, current=None, total=None, turns=None):
    return fold('flow', '运行机制', {
        '团队协作': collaboration(team, pm, direct), '会话绑定': session_flow(),
        '任务调度': route_flow(team, owners), '模型与思考深度': model_flow(team),
        '中台价值': value_flow(current, total, turns)})


def advanced(team, guide, ids, entry, pm, current, total, turns):
    members = team['members']
    mapping = team.get('pm_by_main_cli', {})
    direct = team.get('policies', {}).get('pm_direct_author_by_main_cli', {})
    entries = {}
    for key, mid in mapping.items():
        role = name(members[mid]) + (' · 兼任主写' if direct.get(key) == mid else '')
        entries.setdefault(role, {})[ENTRY.get(key, key)] = None
    config = [(' / '.join(keys), role) for role, keys in entries.items()]
    configs = []
    routing = ''
    for mid in ids:
        cli = members[mid]['cli']
        model, level = model_level(cli, '')
        if cli.get('task_profiles'):
            routing += f'<h3>{esc(name(members[mid]))} · 模型与思考深度</h3>' + routing_view(cli)
        timeout = cli.get('min_timeout_sec')
        configs.append((name(members[mid]), f'{model} · {level}思考深度' + (f' · 最短超时 {timeout} 秒' if timeout else '')))
    entry_label = ENTRY.get(entry, '其他入口' if entry else '未声明')
    pm_label = f'{name(members[pm])} 担任 PM' if pm in members else '未声明 PM（等待 sessions claim）'
    stats = [('当前入口', f'{entry_label} · {pm_label}')]
    for mid in ids:
        stats.append((name(members[mid]), f'当前 {current[mid]} / 累计 {total[mid]} 条 · {turns[mid]} 轮'))
    stats.append(('合计', f'当前 {sum(current.values())} / 累计 {sum(total.values())} 条 · {sum(turns.values())} 轮'))
    # Allowlist public configuration. Never embed raw worker records, prompt text or project metadata.
    public = {key: team[key] for key in ('schema_version', 'pm', 'pm_by_main_cli', 'review_candidates', 'channel_routing', 'task_kinds') if key in team}
    public['members'] = {}
    for mid, member in members.items():
        if member.get('hidden') is True:
            continue
        item = {key: member[key] for key in ('family', 'paused', 'reviewer_families') if key in member}
        if mid in ids:
            item['cli'] = {key: member['cli'][key] for key in ('default_model', 'fixed_model', 'default_effort',
                           'model_by_task_kind', 'effort_by_task_kind', 'min_timeout_sec') if key in member['cli']}
        elif isinstance(member.get('web'), dict):
            item['web'] = {key: member['web'][key] for key in ('default_model', 'default_effort',
                           'worker_effort_levels', 'fast_mode', 'model_by_task_kind',
                           'effort_by_task_kind', 'task_profiles') if key in member['web']}
        public['members'][mid] = item
    summaries = {'dispatch': '先查可用性，再声明主会话。团队任务只指定一位主写。',
                 'gates': '不得自审或同家族互审。PM 兜底主写需要授权和证据。',
                 'autonomy': '只读检查可直接执行；提交、推送和发布须单独授权。',
                 'delivery': '说明结论、分工、验证证据与未覆盖项。',
                 'references': '公域内容按平台规范调研与审稿。',
                 'session-binding': f'切换主会话时重新声明，按最后使用时间保留 {DEFAULT_TTL_DAYS} 天。'}
    sections = guide.get('sections', [])
    guide_rows = [(s['title'], summaries.get(s.get('id'), f'{len(s["items"])} 条规则')) for s in sections]
    raw = {'team': public, 'guide': {'sections': [s['title'] for s in sections]},
           'bindings': {'current': sum(current.values()), 'total': sum(total.values()), 'turns': sum(turns.values())}}
    return fold('advanced', '高级配置', {
        '团队配置': '<div class="split"><div><h3>入口与 PM</h3>' + rows(config) + '</div><div><h3>接单默认值</h3>' + rows(configs) + '</div></div>' + routing,
        '协作指南': rows(guide_rows), '会话记录': rows(stats),
        '原始 JSON': '<p>脱敏摘录，仅展示公开配置和会话统计。</p><pre>' + esc(json.dumps(raw, ensure_ascii=False, indent=2)) + '</pre>'})


def render_html(team: dict[str, Any], guide: dict[str, Any], bindings: dict[str, Any], *,
                generated: str | None = None, cooldowns: dict[str, Any] | None = None,
                now: datetime | None = None) -> str:
    members = team['members']
    if cooldowns is None:
        cooldowns = load_cooldowns(now)
    ids = [
        mid for mid in dict.fromkeys([*ORDER, *members])
        if members.get(mid, {}).get('cli') and members.get(mid, {}).get('hidden') is not True
    ]
    owners = channel_owners(members)
    entry, current, total, turns = session_summary(bindings, owners)
    pm = resolve_active_pm(team, main_cli=entry, required=False)
    direct = bool(pm) and team.get('policies', {}).get('pm_direct_author_by_main_cli', {}).get(entry) == pm
    cards, panels = member_views(team, ids, pm, direct, current, total, cooldowns)
    folds = tools_view(team, ids, cooldowns) + mechanisms(team, owners, pm, direct, current, total, turns)
    folds += advanced(team, guide, ids, entry, pm, current, total, turns)
    template = TEMPLATE.read_text(encoding='utf-8')
    if f'src="{MERMAID_SCRIPT}"' not in template:
        raise ValueError(f'compendium template must reference {MERMAID_SCRIPT}')
    return Template(template).substitute(
        generated=esc(generated or datetime.now().strftime('%Y-%m-%d %H:%M:%S')), cards=cards, panels=panels, folds=folds)


def load_bindings():
    try:
        state = json.loads(BINDINGS_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or not isinstance(state.get('bindings'), dict):
        raise ValueError('会话记录格式错误')
    active = state.get('active_main')
    if active is not None and (not isinstance(active, dict) or not identity(active)):
        raise ValueError('主会话格式错误')
    for row in state['bindings'].values():
        if not isinstance(row, dict) or not identity(row) or not (row.get('worker') or row.get('worker_member')):
            raise ValueError('成员会话格式错误')
    return state


def atomic_write(output, content):
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=output.parent, delete=False)
    try:
        with tmp:
            tmp.write(content)
        os.replace(tmp.name, output)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default=str(DEFAULT_OUT), help='output HTML path')
    parser.add_argument('--check', action='store_true', help='verify report without writing')
    args = parser.parse_args()
    output = Path(args.out)
    try:
        team, guide, bindings = load_team(TEAM_PATH), load_guide(GUIDE_PATH), load_bindings()
        if args.check:
            saved = output.read_text(encoding='utf-8')
            stamp = re.search(r'<time>(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)</time>', saved)
            if not stamp or saved != render_html(team, guide, bindings, generated=stamp[1]):
                raise ValueError('报告需要更新')
        else:
            atomic_write(output, render_html(team, guide, bindings))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError) as exc:
        print(f'共事录：{exc}', file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
