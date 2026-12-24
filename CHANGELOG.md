# 变更记录

本文件记录 Co-Work Compendium 的对外可见变更。版本号遵循语义化版本：破坏性架构升级或主要能力迭代为主版本，向后兼容的新增能力为次版本。

## v3.0.0 — 原生 macOS 桌面胶囊 HUD、9 成员插件化中台与四阶段架构大瘦身

### Added

- **原生 macOS 顶部悬浮胶囊 HUD (`src/cowork/pill/CoWorkPill.swift`)**：
  - 纯 Swift 6 + SwiftUI 编译（`-O -warnings-as-errors`，零第三方依赖），支持左右拖拽、呼吸态工作环、PM 皇冠标识、9 CLI 成员标识图标与按额度比例动态收缩的进度环（绿/黄/红/虚线置灰）。
  - 支持折纸飞机曲线派单飞行与完成返航动画、实时状态气泡、展开式 9 成员团队总览卡、单成员详情卡（官方余额/窗口额度、缓存命中率、净输入、24h Tokens 柱状图与 K/M/B 计数及多日冷却 `XdYh` 格式化）。
- **实时 Web SSE 控制台 (`src/cowork/dashboard.py`, `src/cowork/dashboard.html`)**：
  - 零构建单文件 HTML + SSE 推送，支持明暗双主题；实时展示派单流、9 成员健康状态、交付首过率、综合缓存命中率、今日 Token 消耗与日志尾流，并提供一键 `Terminal 接管`。
- **交互式 CLI 发现与首次初始化 (`manage.py init`)**：
  - 支持自动扫描本机已安装 CLI 与推荐跨家族组合，交互勾选加入团队的成员并指定默认 PM；未选中或未安装的成员自动从桌面胶囊 HUD、Web 控制台与 `doctor` 检查中隐藏（支持 `--dry-run` 与非交互 `--members` / `--pm` 参数）。
- **9 CLI + 2 Web 可插拔适配层 (`src/cowork/adapters/`)**：
  - 统一 9 个标准 CLI 成员 ID（`antigravity`、`claude`、`codex`、`deepseek`、`doubao`、`codebuddy`、`aws_quick`、`grok`、`gemini_pi`）及 2 个可选 Web 媒体渠道（`google_flow` / `chatgpt_web`），统一 `WorkerAdapter` 协议与跨家族只读复核门禁。
- **公开仓自动化脱敏强门禁 (`tools/audit_public_repo.py`)**：
  - 新增自动化脱敏与合规审计脚本，提交或发版前自动拦截私域路径、个人凭据、拼音残留 ID、旧仓库归属与死链接回退。
- **官方额度探针、跨会话自动冷却与高峰避让窗口 (`provider_quota.py`, `quota.py`)**：
  - 支持主流 CLI / API 官方额度与余额探针；任意会话撞到 `429 / usage limit` 时自动写入共享冷却文件，阻止其他会话继续盲派。
  - 新增 `avoid_windows` 配置，支持工作日高峰时段软降权（仍可按需显式派单）。
- **一键前置 Terminal 接管 (`manage.py resume` / `terminal.py`)**：
  - 从胶囊或 Web 控制台点击 `接管 ↗` 或执行 `manage.py resume --task-id <ID>` 时，自动使用原生会话 ID 拉起 macOS Terminal 并置顶到最前窗口。
- **v3.0 视觉展示包 (`docs/assets/showcase/`) & 9 枚极简几何成员图标 (`docs/assets/members/`)**：
  - 提供全脱敏独立合成演示服务实机录制的 Hero 总览图、胶囊飞行图、团队总览卡、成员详情卡、暗色 Web 控制台截图、130 帧动态演示 GIF (`pill-demo.gif`) 与 1080p 高清演示视频 (`demo-v3.mp4`)。

### Changed

- **四阶段架构瘦身（净减 7,700+ 行冗余代码）**：
  - **Phase 1**：`CoWorkPill.swift` 移除旧版像素宠物画布、死代码视图与 690 行手工 SVG 解析器，改用 18 行原生 `GeminiStarShape`。
  - **Phase 2**：移除脆弱的旧版交互式 Terminal 自动键入与屏幕抓取引擎（`terminal.py` 精简至 133 行），全面统一到原生非交互流 + 显式前置 `resume` 接管。
  - **Phase 3**：清理 `reviews.py`、`dispatch.py`、`pill/manager.py` 重复逻辑与死函数。
  - **Phase 4**：移除 1,253 行 SQLite 镜像 (`store.py`)，在 `budget.py` 中以线程安全的 `(inode, mtime_ns, size)` + `pre_stat == post_stat` 进程内缓存直读 JSONL 账本。
- **成员 ID 全面专业化与资源路径治理**：
  - 将历史内部拼音代号统一专业化为 `gemini_pi`（Gemini Pi）与 `aws_quick`（AWS Quick），贯穿配置、适配器、门禁、HUD、文档与技能说明。
  - 移除重复的 `tools/vendor/mermaid.min.js`，统一保留 `docs/vendor/mermaid.min.js` 并修复 GitHub Pages 离线/在线图谱资源加载路径。
- **可移植测试夹具**：`tools/restart_cowork_http_mcp.sh` 支持 `COWORK_MCP_PYTHON` 覆盖（生产 MCP 服务默认使用 `tools/.venv/bin/python` 保证依赖隔离，单测中自动注入当前 `sys.executable`），全新克隆无需预装 `tools/.venv` 即可直接跑通全部 **495 项** 单元与集成测试（含脱敏门禁与 Swift 6 编译校验）。

---

## v2.0.0 — Code-First 可执行协作中台与 MCP 桥接

### Added

- 引入 `manage.py` 统一 CLI 与 `src/cowork/` 可执行内核（`config` / `gate` / `pm` / `dispatch` / `router` / `budget` / `sessions` / `quota` / `mcp_server`）。
- 新增 MCP Streamable HTTP / stdio 服务与探活控制脚本（`tools/cowork_mcp.py`、`tools/restart_cowork_http_mcp.sh`）。
- 新增可离线打开的互动团队图谱生成器（`tools/render_compendium_html.py` → `docs/index.html`）与手绘成员图标。
- 新增 `config/team.json` 与 `config/guide.json` 单一事实源及完整单元测试套件。

---

## v1.1.0 — 视觉门禁、活性约定与协作通道

### Added

- `SOP.template.md` 新增 **§6 视觉与交互类任务门禁**（先定锚 → 审实机图 → 后总装；双绿灯终验；含交互与动效证据要求与放行责任）。
- `SOP.template.md` 新增 **§7 协作通道与降噪约定**（控制面/数据面分离、群内消息类型白名单、点对点优先、上下文包复用、压缩不替代原始来源、静默约定归属各自档案）。
- `SOP.template.md` §3「2) 派单」增补 **活性约定与心跳探活**与隔离前置；§3「3) 执行」增补 **熔断与写锁回收**；§3「4) 只读互审」增补 **异构原则**；§3「5) 透明留痕与机检验收」增补 **验收分层**。
- 新增 **`tasks/visual_spec.template.md`**：视觉基线模板。

## v1.0.0 — 首版

### Added

- `SOP.template.md`、`Team.template.md`、`PROJECTS.template.md`、`GLOBAL_RULE.snippet.md`、`tasks/README.md`、`FAQ.md`、`CONTRIBUTING.md`、`LICENSE`（MIT）、`.gitignore`。
