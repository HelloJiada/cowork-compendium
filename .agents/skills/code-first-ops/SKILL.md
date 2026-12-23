---
name: code-first-ops
description: >-
  Use before starting ANY task in The Co-Work Compendium workspace (video/image,
  research, writing, ops, or code): first route single-agent vs team, claim the
  main session, check member availability, and dispatch via manage.py instead of
  doing team work directly. Also covers Code-First gates, effort routing, and the
  6 personal projects via workspace_cli.py and per-project manage.py CLIs.
---

# Code-First 协作门禁与个人项目运维手册

## 0. 开工路由（任何任务先做，30 秒）

1. **先判模式**：仅「目标做法明确 + 确定性动作 + 低返工 + 无对外影响」可单兵；视频/图像/公域内容/付费额度/跨文件改动一律走团队（1 写 + 1 跨家族只读审）。
2. **团队开工三步**：`python3 -B "/path/to/cowork-compendium/manage.py" status --json` 查可用性 → `sessions claim --main-cli <cli> --session-id <id>` 绑定当前主会话 → 用 `manage.py pm start --help` 建目标卡，派单沿用 task_id。
3. **PM 对交付负责**：PM 随主会话入口按 `config/team.json` 的 `pm_by_main_cli` 确定（未匹配取 `pm`；当前默认 PM、成员启停与路由以第 1 节自动同步区块及 `manage.py guide --json` / `config/team.json` 为准），直接处理低风险确定性工作。团队任务负责拆单、监活、跨家族复核、验收与返修。DeepSeek在非 PM / 已记录角色切换时调研与复核用 `deepseek_ro`、实施用过门禁的 `deepseek_rw`（仅 `code` / `script`，限工作区）。以 `config/team.json` 和运行时门禁为准，历史授权不构成豁免。
4. **视频/图像默认路由**：以第 1 节受管 `TEAM_ROUTING` 区块与 `config/team.json` 的 `image`/`video` 路由为准，由实时可用成员按通道执行并配跨家族只读复核；派单前用 `pack-context` 打包最小上下文。
5. **派单落地**：走 `dispatch_cli` / `start_cli_job`（或 MCP 等价接口），不要只在对话里口头声称已派单。

6. **监活、排障与返修**：用 `manage.py pm board` 对照原始目标检查进度和全部尝试。**出现问题就解决问题**：成员遇脚本/超时/工具故障必须先定位根因并修复，严禁绕开成员换人；仅当成员已停用（`paused`）或额度耗尽冷却中（`cooldown`）才可不调度（以 `manage.py gate check-skip --member <成员>` 校验；动态低额度预警用 `manage.py quota low/clear-low`，不阻断派单但实时联动看板与胶囊变色）。亲自打开产物，复算数据、实跑代码或审看成片。未达标用 `pm reject` 指明具体差距，同一目标保留 task_id。通过时 `gate check-delivery` 传原 task_id 和精确 attempt_id（PM 直接接手单可省 attempt_id）。机器检查、PM 验收与 Maintainer 认可分开表述。不得因当前主会话或默认 PM 身份而另起同 CLI 自调。
7. **监控与接管**：默认原生非交互流（`terminal=False`）实时写入 `state/monitor/`，用 `manage.py monitor [--follow] [--open] [--active] [--limit 20] [--interval 1.0] [--dry-run] [--json]` 看真实 token/缓存率与最新进度；`--open` 复用单个固定 `cowork-monitor` 窗。需要接手原生会话时用 `manage.py resume --task-id <id> [--member <m>] [--dry-run] [--json]`，校验原生会话文件/ID 后打开单个 Terminal 接管。

8. **任务记录与成本**。建卡只写 `brief.md`。用 `manage.py pm export-thread --task-id <id> [--out <path>] [--json]` 导出尝试、用量及验收意见。用 `manage.py route --report --json` 查看任务首过率、返修轮次与每项交付的净输入，历史统计不会调整推荐档位。用 `manage.py cleanup --dry-run` 预览失效派单和过期锁的清理范围。

## 1. 团队协作硬门禁（机器真源：`config/team.json`）

<!-- AUTO-GENERATED:TEAM_ROUTING:START -->
> 本区块由 `python3 -B tools/sync_code_first_skill.py` 从 `config/team.json` 自动生成，请勿手工修改；运行时真源以 `manage.py guide --json` / `config/team.json` 为准。

- **默认 PM**：`xiaolongbao`（Gemini Pi）
- **活跃成员**：`antigravity`（Antigravity / `gemini`）、`claude`（Claude / `gpt`）、`codex`（Codex / `gpt`）、`deepseek`（DeepSeek / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`xiaolongbao`（Gemini Pi / `gemini`）、`xiaohanbao`（AWS Quick / `aws_quick`）、`grok`（Grok / `grok`）、`doubao`（Doubao / `doubao`）、`codebuddy`（CodeBuddy / `tencent`）、`chatgpt_web`（ChatGPT Web / `gpt`）
- **当前暂停成员**：无
- **额度偏紧成员（省着用）**：无
- **主会话 PM 可直接接手（仍须跨家族复核）**：`xiaolongbao`（Gemini Pi，入口 `gemini.app`/`pi`）、`antigravity`（Antigravity，入口 `agy`/`antigravity`）
- **不调度硬边界（`fix_on_error` / `gate check-skip`）**：仅允许在成员 `paused`（已停用） 或 `cooldown`（额度耗尽冷却中） 时不调度；遇工具/超时/脚本异常一律先定位修复，禁止绕开成员
- **审阅候选（`review_candidates`）**：`xiaohanbao`、`doubao`、`grok`、`codebuddy`、`deepseek`、`codex`、`claude`、`antigravity`
- **网页渠道模型与思考深度**：`chatgpt_web`（默认 `gpt-5-pro` / `medium`，自动封顶 `high`，`Fast` 关；分档：`image_complex`→`gpt-5-pro`/`high`、`image_draft`→`gpt-5`/`low`、`video_fallback`→`gpt-5-pro`/`medium`）

| `task_kind` | 路由通道（`channel_routing`） |
| --- | --- |
| `deterministic` | `local_script` |
| `research` | `xiaolongbao`, `xiaohanbao`, `doubao_ro`, `grok_ro`, `codebuddy_ro`, `deepseek_ro` |
| `planning` | `xiaolongbao`, `xiaohanbao`, `doubao_ro`, `grok_ro`, `deepseek_ro` |
| `writing` | `xiaolongbao`, `xiaohanbao`, `doubao_ro`, `grok_ro`, `codebuddy_ro` |
| `novel_writing` | `xiaolongbao`, `xiaohanbao`, `doubao_ro`, `grok_ro` |
| `doc_review` | `xiaohanbao`, `doubao_ro`, `grok_ro`, `deepseek_ro`, `codex_ro` |
| `second_opinion` | `xiaohanbao`, `doubao_ro`, `grok_ro`, `deepseek_ro`, `codex_ro` |
| `code` | `xiaolongbao`, `doubao_rw`, `grok_rw`, `deepseek_rw`, `codebuddy_rw` |
| `script` | `codebuddy_rw`, `doubao_rw`, `xiaolongbao`, `grok_rw`, `deepseek_rw` |
| `image` | `google_flow`, `chatgpt_web` |
| `video` | `google_flow`, `chatgpt_web` |
<!-- AUTO-GENERATED:TEAM_ROUTING:END -->

1. **派单前校验角色与跨家族边界**：
   ```bash
   python3 -B "/path/to/cowork-compendium/manage.py" gate check-role \
     --author claude --reviewer deepseek
   ```
2. **任务分流**：当前默认 PM、成员状态与各 `task_kind` 路由通道统一以上方自动同步区块为准（由 `config/team.json` 生成，运行时以 `manage.py guide --json` 为准）。`research` / `planning` / `writing` / `doc_review` / `second_opinion` 使用本地 CLI，无需 Web 回执。同家族成员严禁互审（如 `gemini` 家族成员产出须由 `gpt` 或 `deepseek` 家族独立审查）。认证或验证码问题立即停手报告，图片和视频均禁止降级。
3. **交付前核验三项证据**，包括 `brief.md`、作者日志、复核文件。可选的 `thread.md` 如存在，须为独立非空常规文件。
   ```bash
   python3 -B "/path/to/cowork-compendium/manage.py" gate check-delivery \
     --task-dir "<任务目录>" --author claude --reviewer deepseek \
     --author-log "<写者日志>" --review-file "<审者回执>" --task-kind "<类型>" --task-id "<任务编号>" --attempt-id "<派单编号>"
   ```
   - Web-first 另传 `--web-receipt`；代码实测可传 `--verify-evidence`（并可加 `--require-matching-fingerprint` 强绑当前工作区指纹）。选项见 `gate check-delivery --help`。
   - **硬约束同步**：`check-delivery` 强制传 `--task-kind`（禁止省略）；运行时 PM 真源统一为 `resolve_active_pm()`（环境变量 `COWORK_ACTIVE_PM` 或 `team.json["pm"]`），严禁自报 `--pm` 绕过兜底证据；修改 `src/cowork/` 后须先 `bash tools/restart_cowork_http_mcp.sh`，再以 `python3 -B manage.py doctor` 验证 `ok: true` 且 `mcp_http.stale: false`。
   - MCP 派单用 `dispatch_cli` / `dispatch_deepseek`，长任务用 `start_cli_job` / `start_deepseek_job` 配合 `read_job`；`dispatch_cli` / `start_cli_job` 需传 `reviewer` 与 `task_kind`，`dispatch_deepseek` / `start_deepseek_job` 非 `research` 任务需传 `author` 与 `task_kind`，才能在启动前核验对应门禁。
   - 全部核心入口、验证配方与已知暗坑速查见 `references/feature-map.md`。

## 2. 团队 CLI 动态配档与避坑（真源：`config/team.json` + `config/deepseek_patches/`）

- **Code-First 铁律（规则进代码，不靠文档人治）**：凡新增/调整协作规则（配档、PM 真源、成员启停、`channel_routing`、门禁条件），必须优先落入 `config/team.json` 与 `src/cowork/` 启动强校验；修改 `config/team.json` 后必跑 `python3 -B tools/sync_code_first_skill.py` 同步受管区块（由 `tests/test_skill_sync.py` 在 `manage.py check` 中拦截漂移）。
- **按 `config/team.json` 配档与自动路由思考档**：各 CLI 的底模与启停状态以 `manage.py status --json`、`TEAM_ROUTING` 区块及 `config/team.json` 为准（固定底模成员禁止动态传 `model`）；选人优先按 `manage.py status --json` 与 `TEAM_ROUTING` 实时可用成员及跨家族规则匹配，不假定特定成员在线。`deterministic`/`script`/`research` 自动路由 `low`，其余 5 类（含 `planning`/`doc_review`/`second_opinion`）统一封顶 `medium`（仅极端 L4 疑难单显式传 `high`），且本机 `~/.codex/config.toml` 全局默认同步保持 `medium` 防止手跑偷烧 `high`。派单时**默认不手传 `effort`**，由 `dispatch.py` 按 `config/team.json` 的 `effort_by_task_kind[task_kind]` 自动路由（优先级：显式覆盖 > `effort_by_task_kind` > `default_effort`）。同家族成员严禁互审。
- `deepseek`（aliases: `ds`）经 `config/deepseek_patches/<off|low|high|max>.yml` 自动切档，不设人为短超时。首选 `ds deepseek --profile headless --patch config/deepseek_patches/<level>.yml --permission-mode read-only --json -`（找不到 `ds` 时回退 `deepseek`）。**参数顺序**：`--patch <path>` 属于 launcher 选项，必须写在 app-args（如 `--permission-mode read-only --json -`）**之前**，放在 `--permission-mode` 之后会被 `headless` 子应用报 `unknown option '--patch'`。
- 列表类 prompt 加首行引导语，避免以 `-` 起头被 `dispatch` 拒绝。
- **严禁绕开 `cowork.dispatch` 手拼裸 CLI**：无论是否挂载 `cowork` MCP，所有团队派单（`xiaolongbao` / `deepseek_rw` / `codex_rw` / `codex_ro` / `deepseek`）一律通过 `PYTHONPATH="/path/to/cowork-compendium/src" python3 -B -c "from cowork.dispatch import dispatch_cli, dispatch_deepseek ..."`（或 MCP 等价工具）执行，默认 `terminal=False` 走原生非交互流（真只读沙箱 `codex_ro --sandbox read-only` / `deepseek_ro --permission-mode read-only`，100% 真实 usage 与 monitor 事件，不弹窗）并必传 `task_id`（自动记录 `pm board`、绑定 `task_sessions.json` 支持热续接并通过 `gate check-delivery`）；仅需人工接管时才显式 `terminal=True`，或用 `manage.py resume --task-id <id> --member <m>` 打开单个 Terminal 接管。注意写者传通道名（如 `codex_rw`/`deepseek_rw`/`xiaolongbao` 而非裸 `codex`），绝不手拼裸 `codex exec` / `ds deepseek` 绕开。
- **`claude` 写单必传最小 `allowed_tools`**：`config/team.json` 中 `claude` 默认 `base_args` 仅含 `["-p"]`，不授予写文件或跑测试权限；派发写码/改文件/跑测试任务时必须显式传 `allowed_tools`（推荐最小集 `["Read", "Write", "Edit", "Glob", "Grep", "Bash(python3:*)", "Bash(pytest:*)"]`，刻意不放行 `git` 防误提交），否则会空跑一轮回报未授权。
- **外部材料与跨仓切片先落盘**：写者/审者需要读取外部文档或跨仓库代码（如双端工程 diff）时，由 PM 先打包切片落盘至当前任务目录，再派发审者只读核验（跨仓只读复核默认即 `dispatch_deepseek(..., terminal=False)` 原生非交互流），防止全仓盲搜浪费 token，并可通过 `manage.py monitor --json` 查看真实进度与 token。
- **显式 `effort` 覆盖红线**：常规派单省略 `effort` 让机器自动路由；仅当确需突破默认映射（如 L4 疑难升 `xhigh`/`max` 或纯机械单行修复降 `low`）时才显式传参，日志会标记覆盖来源以备审计。
- **多子单「2 写 1 审」并行提速**：当任务包含 ≥2 个文件互不重叠的独立子模块/提案时，可将文件集合严格切分，按 `manage.py status --json` 与 `TEAM_ROUTING` 选出实时可用的写者并行各自只改分配文件（避免单写 900s 超时），再统一交与所有写者均跨家族的实时可用只读审者做 1 轮独立终审。
- **大单超时防线与单测基类**：单次涉及 ≥4 个新文件/大脚本时避免单次把全部需求塞给 `xhigh`/`max` 撞超时（可按模块拆单，明确规格单用 `medium`/`high`）；本仓 `manage.py check` 使用标准库 `unittest` 发现机制，新增单测一律继承 `unittest.TestCase` 以同时兼容 `manage.py check` 与 `pytest`。
- **默认原生非交互流与 Gemini 降级排查**：派发 `codex_ro` / `xiaolongbao` 等 CLI 默认 `terminal=False` 走原生非交互流（恢复真只读沙箱与 100% 真实 usage，实时写入 `state/monitor/`；需可见终端时显式 `terminal=True`；若 `config/team.json` 的 `policies.require_visible_terminal` 显式设为 `true` 仍会拦截无头派单）。用 `manage.py monitor [--follow] [--open] [--json]` 监活（固定单窗 `cowork-monitor` 不重复弹窗），用 `manage.py resume --task-id <id> [--member <m>] [--dry-run]` 一键接管原生会话。若 `xiaolongbao` 报 `[MODEL_DOWNGRADE_REJECTED]`，先提示用户关闭 Gemini App 设置中的 `Auto model selection` 开关。
- **长文档写作降级与门禁边界**：`deepseek_rw` 门禁默认仅放行 `code`/`script` 任务；跨类写入须显式通过门禁或拆分为只读审阅。
- **重大取舍合议必拉齐已恢复额度的活跃成员**：发起重大方向/模式取舍合议前，须先核实当前所有活跃成员的冷却窗口是否已过（不沿用上一时段失效的冷却记忆）；当 `xiaolongbao`、`deepseek`、`codex` 均可用时，重大决策优先走三方跨家族合议，降低双人合议的共同盲区。
- **`dispatch_cli` 返回类型、`task_profile` 与配额耗尽补位**：`cowork.dispatch.dispatch_cli` / `dispatch_deepseek` 返回纯字符串 `str`（非 `dict`，勿调用 `.get()`）；严禁手传 `model`/`effort`，统一通过 `config/team.json` 的 `task_profile`（如 `decision` / `doc_review` / `design` / `copy`）路由；若 `xiaolongbao` 返回真实配额耗尽（`Google Gemini quota exhausted`），须如实上报错误由用户决定是否由主会话/其余成员补位，并保持 `author` 与 `reviewer` 严格跨家族过 `gate check-delivery`（先 `pm reject` 缺陷轮次，再传最终通过轮次精确 `attempt_id`）。
- **跨家族 Review 控轮省 token 纪律**：派发 `codex_ro` / `deepseek_ro` 复核代码时，Prompt 须明确限定「仅报告真实生产/安全/回归 P0–P1 缺陷并附真实数据或运行代码探针，严禁构造合成 DOM/假想边界无限吹毛求疵」；缺陷修复后的复核轮次仅核验上轮所指缺口是否闭环、不再扩大范围，以高信噪比 1–2 轮收敛。
