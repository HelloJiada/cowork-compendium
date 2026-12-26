---
name: code-first-ops
description: >-
  Use before starting ANY task in The Co-Work Compendium workspace (video/image,
  research, writing, ops, or code): first route single-agent vs team, claim the
  main session, check member availability, and dispatch via manage.py instead of
  doing team work directly. Enforces Code-First cross-family gates, effort
  routing, quota hygiene, and delivery verification.
---

# Code-First 多 Agent 协作门禁与路由规范

## 0. 开工路由（任何任务先做，30 秒）

1. **先判模式**：仅「目标做法明确 + 确定性动作 + 低返工 + 无对外影响」可单兵；视频/图像/公域内容/付费额度/跨文件改动一律走团队（1 写 + 1 跨家族只读审）。
2. **团队开工三步**：`python3 -B manage.py status --json` 查实时可用性 → `python3 -B manage.py sessions claim --main-cli <cli> --session-id <id>` 绑定当前主会话 → 用 `python3 -B manage.py pm start --help` 所列字段建目标卡，后续派单沿用同一 `task_id`。
3. **PM 对交付负责**：PM 随主会话入口按 `config/team.json` 的 `pm_by_main_cli`（或 `COWORK_ACTIVE_PM`）动态确定，无静态默认 PM 兜底（桌面端主会话对应 `antigravity`，独立 CLI 执行位对应 `agy_worker`；当前成员启停与路由以第 1 节自动同步区块及 `manage.py guide --json` / `config/team.json` 为准）。低风险确定性工作由 PM 直接处理；团队任务由 PM 负责拆单、监活、跨家族复核、验收与返修。`deepseek` 在非 PM 角色时调研与复核走 `deepseek_ro`，实施走过门禁的 `deepseek_rw`（默认仅放行 `code` / `script`，限工作区内）。一切以 `config/team.json` 和运行时门禁为准，历史口头授权不构成豁免。
4. **视频/图像默认路由**：以第 1 节受管 `TEAM_ROUTING` 区块与 `config/team.json` 的 `image` / `video` 路由为准，由实时可用成员按通道执行并配跨家族只读复核；派单前用 `pack-context` 打包最小上下文切片。
5. **派单落地**：走 `dispatch_cli` / `start_cli_job`（或 MCP 等价接口），不得只在对话里口头声称已派单。
6. **监活、排障与返修**：用 `python3 -B manage.py pm board --task-id <id>` 对照原始目标检查进度与全部尝试。**遵循 `fix_on_error` 遇错先修原则**：成员遇脚本、超时或工具故障必须先定位根因并修复，严禁绕开成员直接换人；仅当成员已停用（`paused`）或额度耗尽冷却中（`cooldown`）时，经 `python3 -B manage.py gate check-skip --member <成员>` 校验后才可不调度（低额度预警通过 `manage.py quota low/clear-low` 维护，不阻断派单但实时联动看板与胶囊配色）。PM 须亲自核验产物（复算数据、实跑代码、审看成片或渲染图），未达标用 `pm reject` 指明具体缺口并保留原 `task_id`。通过时 `gate check-delivery` 须传入原 `task_id` 与精确 `attempt_id`（PM 直接接手单可省 `attempt_id`）。机器检查、PM 验收与用户认可分开表述；严禁因主会话或默认 PM 身份另起同 CLI 自调。
7. **监控与接管**：默认原生非交互流（`terminal=False`）实时写入 `state/monitor/`，用 `python3 -B manage.py monitor [--follow] [--open] [--active] [--limit 20] [--interval 1.0] [--dry-run] [--json]` 查看真实 token、缓存率与最新进度；`--open` 复用单个固定 `cowork-monitor` 窗口。需人工接手原生会话时运行 `python3 -B manage.py resume --task-id <id> [--member <m>] [--dry-run] [--json]`，校验原生会话文件/ID 后前置打开单个 Terminal 接管。
8. **任务记录与成本**：`pm start` 建卡默认仅写 `brief.md`，按需用 `python3 -B manage.py pm export-thread --task-id <id> [--out <path>] [--json]` 导出尝试记录、用量与验收意见。用 `python3 -B manage.py route --report --json` 查看首过率、平均返修轮次与每项交付净输入（历史统计仅供诊断，不自动改写推荐档位）。用 `python3 -B manage.py cleanup --dry-run` 预览失效派单与过期锁清理范围。

## 1. 团队协作硬门禁（机器真源：`config/team.json`）

<!-- AUTO-GENERATED:TEAM_ROUTING:START -->
> 本区块由 `python3 -B tools/sync_code_first_skill.py` 从 `config/team.json` 自动生成，请勿手工修改；运行时真源以 `manage.py guide --json` / `config/team.json` 为准。

- **实时 PM 判定**：无静态兜底；完全由当前主会话入口（`sessions claim` / `COWORK_ACTIVE_PM`）按 `pm_by_main_cli` 动态确定
- **活跃成员**：`antigravity`（Antigravity / `gemini`）、`claude`（Claude / `gpt`）、`codex`（Codex / `gpt`）、`deepseek`（DeepSeek / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`gemini_pi`（Gemini Pi / `gemini`）、`aws_quick`（AWS Quick / `aws_quick`）、`grok`（Grok / `grok`）、`doubao`（Doubao / `doubao`）、`codebuddy`（CodeBuddy / `tencent`）、`agy_worker`（AGY / `gemini`）、`chatgpt_web`（ChatGPT Web / `gpt`）
- **Tier-1 核心成员**：`antigravity`（Antigravity / `gemini`）、`codex`（Codex / `gpt`）、`deepseek`（DeepSeek / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`gemini_pi`（Gemini Pi / `gemini`）、`agy_worker`（AGY / `gemini`）、`chatgpt_web`（ChatGPT Web / `gpt`）
- **Tier-2 外围可插拔成员**：`claude`（Claude / `gpt`）、`aws_quick`（AWS Quick / `aws_quick`）、`grok`（Grok / `grok`）、`doubao`（Doubao / `doubao`）、`codebuddy`（CodeBuddy / `tencent`）
- **当前暂停成员**：无
- **低额度预警成员**：无
- **主会话 PM 可直接接手（仍须跨家族复核）**：无
- **不调度硬边界（`fix_on_error` / `gate check-skip`）**：仅允许在成员 `paused`（已停用） 或 `cooldown`（额度耗尽冷却中） 时不调度；遇工具/超时/脚本异常一律先定位修复，禁止绕开成员
- **审阅候选（`review_candidates`）**：`codex`、`agy_worker`、`aws_quick`、`doubao`、`grok`、`deepseek`、`codebuddy`、`claude`
- **网页渠道模型与思考深度**：`google_flow`（默认 `imagen-4` / `high`，自动封顶 `high`，`Fast` 关；分档：`image_draft`→`imagen-3`/`medium`、`video_default`→`veo-3-flash`/`medium`）；`chatgpt_web`（默认 `gpt-5-pro` / `medium`，自动封顶 `high`，`Fast` 关；分档：`image_complex`→`gpt-5-pro`/`high`、`image_draft`→`gpt-5`/`low`、`video_fallback`→`gpt-5-pro`/`medium`）

| `task_kind` | 路由通道（`channel_routing`） |
| --- | --- |
| `deterministic` | `local_script` |
| `research` | `gemini_pi`, `agy_ro`, `codex_ro`, `aws_quick`, `doubao_ro`, `grok_ro`, `codebuddy_ro`, `deepseek_ro` |
| `planning` | `agy_ro`, `codex_ro`, `aws_quick`, `gemini_pi`, `doubao_ro`, `grok_ro`, `deepseek_ro` |
| `writing` | `gemini_pi`, `agy_ro`, `aws_quick`, `doubao_ro`, `codex_ro`, `grok_ro`, `codebuddy_ro` |
| `novel_writing` | `gemini_pi`, `agy_ro`, `doubao_ro`, `aws_quick`, `grok_ro` |
| `doc_review` | `codex_ro`, `agy_ro`, `aws_quick`, `doubao_ro`, `grok_ro`, `deepseek_ro` |
| `second_opinion` | `codex_ro`, `agy_ro`, `aws_quick`, `doubao_ro`, `grok_ro`, `deepseek_ro` |
| `code` | `agy_rw`, `codex_rw`, `gemini_pi`, `doubao_rw`, `grok_rw`, `deepseek_rw`, `codebuddy_rw` |
| `script` | `codebuddy_rw`, `agy_rw`, `codex_rw`, `doubao_rw`, `gemini_pi`, `grok_rw`, `deepseek_rw` |
| `image` | `chatgpt_web`, `google_flow` |
| `video` | `google_flow`, `chatgpt_web` |
<!-- AUTO-GENERATED:TEAM_ROUTING:END -->

1. **派单前校验角色与跨家族边界**：
   ```bash
   python3 -B manage.py gate check-role --author claude --reviewer deepseek
   ```
2. **任务分流**：当前实时 PM 判定规则、成员状态与各 `task_kind` 路由通道统一以上方自动同步区块为准（运行时以 `manage.py guide --json` 为准）。`research` / `planning` / `writing` / `doc_review` / `second_opinion` 使用本地 CLI，无需 Web 回执。同家族成员严禁互审（如 `gemini` 家族成员 `antigravity` / `agy_worker` / `gemini_pi` 产出须由非 `gemini` 家族成员独立审查，`gpt` 家族 `claude` / `codex` 同理）。遇登录失效或人机验证立即停手报告用户，图片与视频任务均禁止擅自降级。
3. **交付前核验三项证据**：必须具备 `brief.md`、作者日志与跨家族复核文件；可选的 `thread.md` 如存在，也须为独立、非空常规文件。
   ```bash
   python3 -B manage.py gate check-delivery \
     --task-dir "<任务目录>" --author claude --reviewer deepseek \
     --author-log "<写者日志>" --review-file "<审者回执>" \
     --task-kind "<类型>" --task-id "<任务编号>" --attempt-id "<派单编号>"
   ```
   - Web-first 任务另传 `--web-receipt`；代码实测可传 `--verify-evidence`（并可加 `--require-matching-fingerprint` 强绑当前工作区指纹）。完整参数见 `python3 -B manage.py gate check-delivery --help`。
   - **硬约束同步**：`check-delivery` 必传 `--task-kind`；运行时 PM 真源统一由 `resolve_active_pm()` 解析（`COWORK_ACTIVE_PM` 环境变量或 `team.json` 配置），严禁伪造 `--pm` 绕过兜底证据；修改 `src/cowork/` 后须先执行 `bash tools/restart_cowork_http_mcp.sh`，再运行 `python3 -B manage.py doctor --json` 核验 `ok: true` 且 `mcp_http.stale: false`。
   - MCP 派单使用 `dispatch_cli` / `dispatch_deepseek`，长任务使用 `start_cli_job` / `start_deepseek_job` 配合 `read_job`；派单时按接口要求传入 `reviewer` / `author` 与 `task_kind`，在启动前完成门禁校验。
   - 全部派单参数、日志落盘与门禁核验避坑见 `references/dispatch-and-gate-pitfalls.md`。

## 2. 团队 CLI 动态配档与工程避坑（真源：`config/team.json`）

- **Code-First 铁律（规则进代码，不靠文档人治）**：凡新增或调整协作规则（配档、PM 真源、成员启停、`channel_routing`、门禁条件），必须优先落入 `config/team.json` 与 `src/cowork/` 运行时强校验；修改 `config/team.json` 后必跑 `python3 -B tools/sync_code_first_skill.py` 同步受管区块（`tests/test_skill_sync.py` 会在 `manage.py check` 中拦截漂移）。
- **按 `config/team.json` 自动路由模型与思考档位**：各 CLI 的底模与启停状态以 `manage.py status --json`、`TEAM_ROUTING` 区块及 `config/team.json` 为准（固定底模成员禁止动态传 `model`）；选人优先按实时可用成员与跨家族规则匹配，不假定特定成员始终在线。派单时**默认不手传 `effort`**，由 `dispatch.py` 按 `config/team.json` 的 `effort_by_task_kind[task_kind]` 自动路由（优先级：显式覆盖 > `effort_by_task_kind` > `default_effort`）；常规任务默认受控在 `low` / `medium`，仅高复杂度疑难单才显式提升档位，日志会记录覆盖来源以备审计。
- **可选推理深度补丁与参数规范**：使用支持推理深度配置补丁的适配器（如 `config/deepseek_patches/`）时，由 `cowork.dispatch` 统一按档位注入启动参数，避免手工拼接命令行参数顺序出错；列表类 Prompt 首行应加引导语，避免以 `-` 开头被参数解析拦截。
- **严禁绕开 `cowork.dispatch` 手拼裸 CLI**：无论是否挂载 `cowork` MCP，所有团队派单（如 `agy_rw` / `agy_ro` / `codex_rw` / `codex_ro` / `gemini_pi` / `aws_quick` / `doubao_rw` / `grok_rw` / `codebuddy_rw` / `deepseek_rw` / `deepseek_ro`）一律通过 `PYTHONPATH=src python3 -B -c "from cowork.dispatch import dispatch_cli, dispatch_deepseek ..."`（或 MCP 等价工具）执行，默认 `terminal=False` 走原生非交互流（真只读沙箱、100% 真实 usage 与 monitor 事件、不弹窗）并必传 `task_id`（自动记录 `pm board`、绑定会话并满足 `gate check-delivery` 追溯）；仅需人工介入时显式 `terminal=True` 或用 `manage.py resume` 前置接管。注意写者传通道名而非裸命令名，严禁手拼裸 CLI 绕过调度与记账。
- **`claude` 写单必传最小 `allowed_tools`**：`config/team.json` 中 `claude` 默认 `base_args` 不授予写文件或跑测试权限；派发写码或改文件任务时须显式传最小工具集（如 `["Read", "Write", "Edit", "Glob", "Grep", "Bash(python3:*)", "Bash(pytest:*)"]`，默认不放行 `git` 防误提交），否则会因未授权空跑。
- **外部材料与跨仓切片先落盘**：写者或审者需要读取外部文档或跨仓库代码 diff 时，由 PM 先打包最小切片落盘至任务目录，再派发只读核验，避免全仓盲搜浪费 token，并通过 `manage.py monitor --json` 追踪进度与用量。
- **多子单「多写 1 审」并行提速**：当任务包含 2 个及以上文件边界完全互不重叠的子模块时，可按单写者隔离严格切分文件集合，由实时可用的写者并行各自修改分配文件，完成后统一交与所有写者均跨家族的只读审者进行独立终审。
- **大单拆分防超时与单测兼容**：单次改动涉及较多新文件或长脚本时优先按模块拆单，避免在最高推理档位单次塞入全部需求导致超时；本仓 `manage.py check` 使用 Python 标准库 `unittest` 发现机制，新增单元测试须继承 `unittest.TestCase` 以同时兼容 `manage.py check` 与 `pytest`。
- **原生非交互流与模型降级排查**：派发 CLI 默认 `terminal=False` 走原生非交互流（若 `config/team.json` 中 `policies.require_visible_terminal` 设为 `true` 则仍会拦截无头派单）。若 `gemini_pi` 报 `[MODEL_DOWNGRADE_REJECTED]`，提示用户检查并关闭对应客户端的自动模型切换（Auto model selection）选项。
- **跨类写入门禁边界**：如 `deepseek_rw` 默认仅放行 `code` / `script` 类型任务，跨类写入须显式满足门禁要求或拆分为只读审阅。
- **重大取舍优先跨家族合议**：发起重大架构或方向取舍合议前，先以 `manage.py status --json` 核对所有活跃成员实时状态与冷却窗口，不沿用过期记忆；当多个异构家族成员均可用时，优先组织三方跨家族合议降低共同盲区。
- **`dispatch_cli` 返回值、`task_profile` 与配额耗尽处理**：`cowork.dispatch.dispatch_cli` / `dispatch_deepseek` 返回纯字符串 `str`（非 `dict`，勿调用 `.get()`）；常规调用统一通过 `config/team.json` 的 `task_profile` 路由模型与档位。若成员返回真实配额耗尽（触发 `cooldown`），须如实上报并由用户确认补位方案，保持 `author` 与 `reviewer` 严格跨家族过 `gate check-delivery`（先 `pm reject` 缺陷轮次，再传最终通过轮次的精确 `attempt_id`）。
- **跨家族 Review 控轮省 token 纪律**：派发只读复核时，Prompt 须明确限定「仅报告真实生产、安全或回归 S1/S2 缺陷并附真实证据或运行复现，不构造假想边界吹毛求疵」；缺陷修复后的复核轮次仅核验上轮缺口是否闭环，不再扩大范围，以高信噪比 1–2 轮收敛。
