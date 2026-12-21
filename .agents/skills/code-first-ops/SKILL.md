---
name: code-first-ops
description: >-
  Use before starting ANY task in The Co-Work Compendium workspace (video/image,
  research, writing, ops, or code): first route single-agent vs team, claim the
  main session, check member availability, and dispatch via manage.py instead of
  doing team work directly. Also covers Code-First gates, effort routing, and
  repository CLI entry points.
---

# Code-First 协作门禁手册

## 0. 开工路由（任何任务先做，30 秒）

1. **先判模式**：仅「目标做法明确 + 确定性动作 + 低返工 + 无对外影响」可单兵；视频/图像/公域内容/付费额度/跨文件改动一律走团队（1 写 + 1 跨家族只读审）。
2. **团队开工三步**：`python3 -B manage.py status --json` 查可用性 → `sessions claim --main-cli <cli> --session-id <id>` 绑定当前主会话 → 用 `manage.py pm start --help` 建目标卡，派单沿用 task_id。
3. **PM 对交付负责**：PM 随主会话入口按 `config/team.json` 的 `pm_by_main_cli` 确定（未匹配取 `pm`；当前默认 PM、成员启停与路由以第 1 节自动同步区块及 `manage.py guide --json` / `config/team.json` 为准），直接处理低风险确定性工作。团队任务负责拆单、监活、跨家族复核、验收与返修。大米饭在非 PM / 已记录角色切换时调研与复核用 `deepseek_ro`、实施用过门禁的 `deepseek_rw`（仅 `code` / `script`，限工作区）。以 `config/team.json` 和运行时门禁为准，历史授权不构成豁免。
4. **视频/图像默认路由**：以第 1 节受管 `TEAM_ROUTING` 区块与 `config/team.json` 的 `image`/`video` 路由为准，由实时可用成员按通道执行并配跨家族只读复核；派单前用 `pack-context` 打包最小上下文。
5. **派单落地**：走 `dispatch_cli` / `start_cli_job`（或 MCP 等价接口），不要只在对话里口头声称已派单。

6. **监活与返修**：用 `manage.py pm board` 对照原始目标检查进度和全部尝试。无新证据的重复失败停下换方法。亲自打开产物，复算数据、实跑代码或审看成片。未达标用 `pm reject` 指明具体差距，同一目标保留 task_id。通过时 `gate check-delivery` 传原 task_id 和精确 attempt_id。机器检查、PM 验收与用户认可分开表述。不得因当前主会话或默认 PM 身份而另起同 CLI 自调。

## 1. 团队协作硬门禁（机器真源：`config/team.json`）

<!-- AUTO-GENERATED:TEAM_ROUTING:START -->
> 本区块由 `python3 -B tools/sync_code_first_skill.py` 从 `config/team.json` 自动生成，请勿手工修改；运行时真源以 `manage.py guide --json` / `config/team.json` 为准。

- **默认 PM**：`antigravity`（大豆包）
- **活跃成员**：`antigravity`（大豆包 / `gemini`）、`claude`（克劳德 / `gpt`）、`codex`（可乐 / `gpt`）、`deepseek`（大米饭 / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`xiaolongbao`（小笼包 / `gemini`）、`chatgpt_web`（ChatGPT Web / `gpt`）
- **当前暂停成员**：无
- **审阅候选（`review_candidates`）**：`codex`、`deepseek`、`claude`、`antigravity`

| `task_kind` | 路由通道（`channel_routing`） |
| --- | --- |
| `deterministic` | `local_script` |
| `research` | `xiaolongbao`, `deepseek_ro` |
| `planning` | `xiaolongbao`, `deepseek_ro` |
| `writing` | `xiaolongbao` |
| `novel_writing` | `xiaolongbao` |
| `doc_review` | `codex_ro`, `deepseek_ro` |
| `second_opinion` | `codex_ro`, `deepseek_ro` |
| `code` | `xiaolongbao`, `deepseek_rw` |
| `script` | `xiaolongbao`, `deepseek_rw` |
| `image` | `google_flow`, `chatgpt_web` |
| `video` | `google_flow`, `chatgpt_web` |
<!-- AUTO-GENERATED:TEAM_ROUTING:END -->

1. **派单前校验角色与跨家族边界**：
   ```bash
   python3 -B manage.py gate check-role \
     --author claude --reviewer deepseek
   ```
2. **任务分流**：当前默认 PM、成员状态与各 `task_kind` 路由通道统一以上方自动同步区块为准（由 `config/team.json` 生成，运行时以 `manage.py guide --json` 为准）。`research` / `planning` / `writing` / `doc_review` / `second_opinion` 无需池锁或强制 Web 回执；已移除 Gemini Web 与 Local Qwen Image 通道。同家族成员严禁互审（如 `gemini` 家族成员产出须由 `gpt` 或 `deepseek` 家族独立审查）。认证或验证码问题立即停手报告，禁止降级；视频不允许降级。
3. **交付前校验四件套与防伪造**：
   ```bash
   python3 -B manage.py gate check-delivery \
     --task-dir "<任务目录>" --author claude --reviewer deepseek \
     --author-log "<写者日志>" --review-file "<审者回执>" --task-kind <类型>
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
- **严禁绕开 `cowork.dispatch` 手拼裸 CLI**：无论是否挂载 `cowork` MCP，所有团队派单（`xiaolongbao` / `deepseek_rw` / `codex_rw` / `codex_ro` / `deepseek`）一律通过 `PYTHONPATH=src python3 -B -c "from cowork.dispatch import dispatch_cli, dispatch_deepseek ..."`（或 MCP 等价工具）执行，默认 `terminal=True` 打开可见终端并必传 `task_id`（自动记录 `pm board`、绑定 `task_sessions.json` 支持热续接并通过 `gate check-delivery`）；注意写者传通道名（如 `codex_rw`/`deepseek_rw`/`xiaolongbao` 而非裸 `codex`），绝不手拼裸 `codex exec` / `ds deepseek` 绕开。
- **`claude` 写单必传最小 `allowed_tools`**：`config/team.json` 中 `claude` 默认 `base_args` 仅含 `["-p"]`，不授予写文件或跑测试权限；派发写码/改文件/跑测试任务时必须显式传 `allowed_tools`（推荐最小集 `["Read", "Write", "Edit", "Glob", "Grep", "Bash(python3:*)", "Bash(pytest:*)"]`，刻意不放行 `git` 防误提交），否则会空跑一轮回报未授权。
- **外部材料与跨仓切片先落盘**：写者/审者需要读取外部文档或跨仓库代码（如双端工程 diff）时，由 PM 先打包切片落盘至当前任务目录，再派发审者只读核验（跨仓只读复核优先 `dispatch_deepseek(..., terminal=False)`），既避免交互终端跨目录停滞，又防止全仓盲搜浪费 token。
- **显式 `effort` 覆盖红线**：常规派单省略 `effort` 让机器自动路由；仅当确需突破默认映射（如 L4 疑难升 `xhigh`/`max` 或纯机械单行修复降 `low`）时才显式传参，日志会标记覆盖来源以备审计。
- **多子单「2 写 1 审」并行提速**：当任务包含 ≥2 个文件互不重叠的独立子模块/提案时，可将文件集合严格切分，按 `manage.py status --json` 与 `TEAM_ROUTING` 选出实时可用的写者并行各自只改分配文件（避免单写 900s 超时），再统一交与所有写者均跨家族的实时可用只读审者做 1 轮独立终审。
- **大单超时防线与单测基类**：单次涉及 ≥4 个新文件/大脚本时避免单次把全部需求塞给 `xhigh`/`max` 撞超时（可按模块拆单，明确规格单用 `medium`/`high`）；本仓 `manage.py check` 使用标准库 `unittest` 发现机制，新增单测一律继承 `unittest.TestCase` 以同时兼容 `manage.py check` 与 `pytest`。
