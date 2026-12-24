# 共事录 Feature Map

> 命令从仓库根执行；参数查 `--help`，成员与配档以 [`config/team.json`](../config/team.json) 为准，协作规则/团队可用性/项目入口统一查 `python3 -B manage.py guide`（机器可读：`guide --json`）。

| 能力 | 入口与验证配方 | 关键注意点 |
| --- | --- | --- |
| 首次交互初始化 | `python3 -B manage.py init [--dry-run] [--members a,b --pm a]`。 | 自动扫描本机已安装 CLI 并展示推荐跨家族清单，按需选定活跃成员与默认 PM；未安装或未选中的成员自动在 HUD 与控制台隐藏。 |
| 角色、派单、审稿与交付门禁 | `python3 -B manage.py gate --help`（`check-role` / `check-dispatch` / `check-review` / `check-delivery` / `check-skip`）；代码交付可传 `--verify-evidence <check.json>`。 | 同家族严禁互审（`claude`/`codex` 同属 `gpt`，`antigravity`/`gemini_pi` 同属 `gemini`）；文本类直接走本机 CLI，仅 `image`/`video` 走 Web-first；遵循 `fix_on_error` 原则，仅 `paused`/`cooldown` 可跳过；`check.json` 仅证明单测通过，不替代独立审稿。 |
| 状态与体检 | `python3 -B manage.py status --json`；`python3 -B manage.py doctor --json`。 | `doctor.ok` 仅校验已启用 CLI 的健康状态，逐项核对 `binaries` 与 `mcp_http.stale`。 |
| 语法与全量单测 | `python3 -B manage.py check --json > check.json`；核对退出码 `0`、`syntax.ok` 与 `tests.returncode`。 | `ast.parse` 只查语法；`unittest` 摘要内嵌在 JSON 的 `tests.stderr`。 |
| 公开仓自动化脱敏审计 | `python3 -B tools/audit_public_repo.py`（发版或提交前执行）。 | 自动扫描私域路径、旧用户名、敏感凭据、拼音残留 ID 与死链接，作为公开仓库强门禁拦截脱敏回退。 |
| 按需规范与模板 | 高覆盖审计：[`templates/high-coverage-audit-prompt.md`](../templates/high-coverage-audit-prompt.md)；视觉基线：[`tasks/visual_spec.template.md`](../tasks/visual_spec.template.md)。 | 仅在对应任务按需加载，不常驻通用上下文。 |
| 项目 Skills | [`.agents/skills/code-first-ops/`](../.agents/skills/code-first-ops/SKILL.md)：Code-First 协作路由与门禁规则。 | 机检不替代发布授权、人工视觉核验或恢复授权。 |

## 派单与 MCP 控制面

- **本地派单**：[`src/cowork/dispatch.py`](../src/cowork/dispatch.py) 为唯一派单入口（严禁绕开手拼裸 CLI）。
- **MCP 服务**：[`src/cowork/mcp_server.py`](../src/cowork/mcp_server.py) 提供 `dispatch_cli`、`dispatch_deepseek`、`start_cli_job`、`start_deepseek_job`、`monitor_runs`、`read_job`、`start_codex_review`、`read_codex_review`、`run_ego_browser` 及控制面工具（`status` / `doctor` / `check_role` / `check_dispatch` / `check_review` / `check_delivery`）；[`tools/cowork_mcp.py`](../tools/cowork_mcp.py) 为兼容启动壳。

## 任务记录与成本

- `pm start` 只生成 `brief.md`。交付还需要独立的作者日志与复核文件。可选的 `thread.md` 如存在也须独立、非空且为常规文件。运行 `python3 -B manage.py pm export-thread --task-id <id> [--out <path>] [--json]` 从任务卡和账本生成 Markdown。默认打印，指定路径时原子写入并拒绝软链。
- `python3 -B manage.py route --report --json` 统计有任务编号的调用，包括复核与返修。首过率为没有返修的通过任务数除以通过任务数，平均返修轮次为返修次数除以全部任务数，每项交付净输入为账本净输入总数除以通过任务数。用量含估算时查看 `estimated_calls`。`incomplete_input_calls` 统计输入与缓存、净输入无法对齐的记录数，非零时净输入和缓存率只反映账本已记字段。验收历史仅供诊断，推荐档位按模型能力与配置确定。
- `python3 -B manage.py ui [--open] [--json]` 查看 [实时控制台](http://127.0.0.1:8765/dashboard) 地址与服务状态，`--open` 在 macOS 打开浏览器。服务未启动或代码已更新时先运行 `bash tools/restart_cowork_http_mcp.sh`。页面通过 SSE 同步派单、事件、用量和任务看板，可预览清理、确认执行或接管会话。
- 用量账本以单一 append-only 事实源 `state/usage/ledger.jsonl` 持久化，[`src/cowork/budget.py`](../src/cowork/budget.py) 内置按 `(inode, mtime_ns, size)` 自动失效的进程内快照缓存（写入即时失效，零双写漂移）。
- `python3 -B manage.py pill {start,stop,status,restart,build} [--json] [--force] [--foreground] [--server-url URL] [--expanded]` 管控 macOS 原生顶部悬浮胶囊（`src/cowork/pill/CoWorkPill.swift`，Swift 增量 SHA256 编译到 `state/bin/cowork-pill`）：不抢焦点、无 Dock 图标、避让刘海，实时订阅 `/api/stream`，支持展开态查看派单/事件/团队健康、一键 Terminal 接管与打开完整看板。不会安装 LaunchAgent。
- `monitor --active` 查看进度，`resume --task-id <id> --dry-run` 预览原生会话接管命令，`cleanup --dry-run` 预览失效派单和过期锁的清理范围。以上子命令均通过 `python3 -B manage.py` 运行。
