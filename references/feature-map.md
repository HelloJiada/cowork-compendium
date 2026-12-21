# 共事录 Feature Map

> 命令从仓库根执行；参数查 `--help`，成员与配档以 [`config/team.json`](../config/team.json) 为准，协作规则/团队可用性/项目入口统一查 `python3 -B manage.py guide`（机器可读：`guide --json`）。

| 能力 | 入口与验证配方 | 关键注意点 |
| --- | --- | --- |
| 角色、派单、审稿与交付门禁 | `python3 -B manage.py gate --help`（`check-role` / `check-dispatch` / `check-review` / `check-delivery`）；代码交付可传 `--verify-evidence <check.json>`。 | 同家族严禁互审（`claude`/`codex` 同属 `gpt`，`deepseek`/`pi` 同属 `deepseek`）；文本类直接走本机 CLI，仅 `image`/`video` 走 Web-first；`check.json` 仅证明单测通过，不替代独立审稿。 |
| 状态与体检 | `python3 -B manage.py status --json`；`python3 -B manage.py doctor --json`。 | `doctor.ok` 不代表全部 CLI 可用，逐项核对 `binaries`；空数据库表不代表外部业务数据库健康。 |
| 语法与全量单测 | `python3 -B manage.py check --json > check.json`；核对退出码 `0`、`syntax.ok` 与 `tests.returncode`。 | `ast.parse` 只查语法；`unittest` 摘要内嵌在 JSON 的 `tests.stderr`。 |
| 按需规范与模板 | 高覆盖审计：[`templates/high-coverage-audit-prompt.md`](../templates/high-coverage-audit-prompt.md)；UI 任务卡：[`templates/ui-task-template.md`](../templates/ui-task-template.md)。 | 仅在对应任务按需加载，不常驻通用上下文。 |
| 项目 Skills | [`.agents/skills/`](../.agents/skills/)：`code-first-ops` 等协作技能。 | 机检不替代发布授权、人工视觉核验或恢复授权。 |

## 派单与 MCP 控制面

- **本地派单**：[`src/cowork/dispatch.py`](../src/cowork/dispatch.py) 为唯一派单入口（严禁绕开手拼裸 CLI）。
- **MCP 服务**：[`src/cowork/mcp_server.py`](../src/cowork/mcp_server.py) 提供 `dispatch_cli`、`dispatch_deepseek`、`start_cli_job`、`start_deepseek_job`、`read_job`、`start_codex_review`、`read_codex_review`、`run_ego_browser` 及控制面工具（`status` / `doctor` / `check_role` / `check_dispatch` / `check_review` / `check_delivery`）；[`tools/cowork_mcp.py`](../tools/cowork_mcp.py) 为兼容启动壳。
