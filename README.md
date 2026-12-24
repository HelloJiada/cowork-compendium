<div align="center">

# Co-Work Compendium · 共事录

**面向个人与独立开发者的多 Agent 协同中台（Code-First Hub + Native macOS HUD + Live Web SSE Console）**

[![Version](https://img.shields.io/badge/version-3.0.0-10b981?style=flat-square)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-3b82f6?style=flat-square)](pyproject.toml)
[![macOS HUD](https://img.shields.io/badge/macOS_HUD-Swift_6_Native-000000?style=flat-square&logo=swift&logoColor=white)](#视觉画廊)
[![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP_%2F_stdio-8b5cf6?style=flat-square)](#快速开始)
[![Tests](https://img.shields.io/badge/tests-495_passed-22c55e?style=flat-square)](tests/)
[![License](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [版本日志](CHANGELOG.md) · [互动团队图谱](docs/index.html) · [常见问题](FAQ.md)

<br/>

<img src="docs/assets/showcase/hero-overview.png" alt="Co-Work Compendium v3.0 Overview" width="100%" />

</div>

---

## 为什么做共事录？

当你同时手握多个 AI CLI / 模型订阅（Antigravity、Claude Code、Codex、DeepSeek、Doubao、CodeBuddy、AWS Quick、Grok、Pi / Gemini）时，真正的痛点不是「缺模型」，而是：

- **黑盒失控**：谁在执行任务、运行了多久、烧了多少 Token、卡死了没有，全靠翻终端；
- **盲目互审**：同一个模型自己写完自己点点头，低级边界 Bug 一路放行；
- **额度撞墙**：A 会话刚把某个 CLI 额度打满，B 会话不知道，继续派单反复撞 `429`；
- **模板臃肿**：靠几百行 Markdown 约束 AI，不如用零依赖 Python 门禁 + 原生桌面 HUD 直接把规则跑成代码。

**Co-Work Compendium v3.0** 用「**一套可执行的 Code-First 中台 + 一个悬浮在屏幕顶部的原生 macOS 极简胶囊 + 一个零构建实时 Web SSE 控制台**」，把多 Agent 协同做成看得见、摸得着、可一键前置接管的桌面级工作台。

---

## 动态演示（GIF & 高清视频）

<div align="center">

### 原生 macOS 胶囊实录：折纸飞机派单 → 9 成员总览 → 详情卡 → 跨家族复核返航

<img src="docs/assets/showcase/pill-demo.gif" alt="Co-Work Compendium v3.0 Live macOS Pill Demo" width="820" />

<br/>

> **完整 1080p 演示视频（23.5s · 含原生胶囊 / Web SSE 控制台 / 互动图谱 / CLI 门禁）**：
> - 直接查看仓库视频文件：[`docs/assets/showcase/demo-v3.mp4`](docs/assets/showcase/demo-v3.mp4)
> - 或前往 **[GitHub Release v3.0.0](https://github.com/stilljade/cowork-compendium/releases/tag/v3.0.0)** 在线播放高清成片

</div>

---

## v3.0 核心特性一览

| 模块 | 核心能力 | 入口 |
| :--- | :--- | :--- |
| **Native macOS 桌面胶囊 HUD** | 纯 Swift 6 + SwiftUI 编译（零第三方依赖），悬浮顶部可左右拖拽；9 CLI 成员标识图标 + 动态额度进度环（绿/黄/红/虚线置灰）+ 派单折纸飞机曲线飞行 + 实时对话气泡 + K/M/B 计数 + 24h Tokens 柱图 | `python3 -B manage.py pill start` |
| **实时 Web SSE 控制台** | 零构建单文件 HTML + SSE 推送，明暗双主题；实时派单流、9 CLI 成员健康矩阵、交付首过率、综合缓存命中率、今日 Token 堆叠消耗与日志尾流 | `python3 -B manage.py ui` |
| **9 CLI + 2 Web 可插拔适配层** | 统一 `WorkerAdapter` 协议覆盖 Antigravity / Claude / Codex / DeepSeek / Doubao / CodeBuddy / AWS Quick / Grok / Gemini Pi 共 9 个 CLI 成员（另配 Google Flow / ChatGPT Web 2 个可选媒体渠道），默认原生非交互流 + 100% 真实 usage 落账 | [`src/cowork/adapters/`](src/cowork/adapters/) |
| **额度探针 + 自动冷却 + 高峰避让** | 对接官方额度/余额探针；任意会话撞到 `429 / usage limit` 自动写入跨会话共享冷却（`state/quota_cooldowns.json`），支持工作日高峰时段软避让（`avoid_windows`） | `manage.py quota` / `manage.py status --json` |
| **一键前置 Terminal 接管** | 胶囊或 Web 控制台点击 **`接管 ↗`**（或运行 `manage.py resume`），自动用原会话 ID 拉起 macOS Terminal 并置顶到最前窗口，随时人工接管续聊 | `manage.py resume --task-id <ID>` |
| **Code-First 硬门禁 & 极简瘦身** | 派单前强校验跨家族异构复核（`gate check-role`）、交付前强校验任务卡 + 作者日志 + 复核回执（`gate check-delivery`）；v3.0 移除旧 SQLite 镜像与终端屏幕抓取，净减 **7,700+ 行**，改用 `(inode, mtime_ns, size)` 进程内并发安全缓存 | `manage.py gate` / `manage.py check --json` |

---

## 视觉画廊

<table>
  <tr>
    <td colspan="2" align="center">
      <b>原生 macOS 胶囊 · 折纸飞机派单飞行 + 实时对话气泡</b><br/><br/>
      <img src="docs/assets/showcase/pill-flight.png" alt="macOS Pill Origami Flight" width="100%" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <b>9 成员团队总览（额度进度条 / K·M·B 计数 / 24h Tokens）</b><br/><br/>
      <img src="docs/assets/showcase/pill-team.png" alt="macOS Pill Team Overview" width="100%" />
    </td>
    <td width="50%" align="center" valign="top">
      <b>单成员详情卡（官方余额 / 缓存命中率 / 前置 Terminal 接管 ↗）</b><br/><br/>
      <img src="docs/assets/showcase/pill-member.png" alt="macOS Pill Member Detail" width="100%" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <b>实时 Web SSE 控制台（暗色模式 · 实时流已连接）</b><br/><br/>
      <img src="docs/assets/showcase/web-dashboard.png" alt="Live Web SSE Dashboard" width="100%" />
    </td>
    <td width="50%" align="center" valign="top">
      <b>可离线打开的互动团队图谱（9 CLI 成员极简几何线描图标）</b><br/><br/>
      <img src="docs/assets/showcase/docs-compendium.png" alt="Interactive Compendium" width="100%" />
    </td>
  </tr>
</table>

---

## 快速开始

### 1. 环境要求

- **Python 3.10+**：核心 CLI、门禁、账本、路由与单元测试**仅依赖 Python 标准库**，无需额外安装第三方包即可运行。
- **可选 `[mcp]` 依赖（启用 Web 控制台与桌面胶囊必需）**：**实时 Web SSE 控制台与 macOS 桌面胶囊均通过本机 HTTP MCP 服务（`127.0.0.1:8765`）通信**。启用前需安装可选 `[mcp]` 依赖（例如创建隔离环境 `tools/.venv` 安装 `.[mcp]`），并先执行 `bash tools/restart_cowork_http_mcp.sh` 启动服务，再用 `python3 -B manage.py ui --open` 打开控制台或 `python3 -B manage.py pill start` 启动胶囊。
- **macOS 14+ & Swift 6 (`swiftc`)**：仅运行原生桌面胶囊 HUD 时需要。
- **按需安装成员 CLI**：首次运行 `python3 -B manage.py init` 自动扫描本机已有 CLI 与推荐跨家族清单，由你交互挑选加入团队的成员与默认 PM；未加入/未安装的 CLI 自动从 HUD 与控制台隐藏。

### 2. 一分钟上手

```bash
git clone https://github.com/stilljade/cowork-compendium.git
cd cowork-compendium

# 1. 首次交互初始化：扫描本机已有 CLI & 推荐跨家族清单 → 选出加入团队的成员 → 指派默认 PM
#    （只显示你加入团队的 CLI；未安装/未选中的 CLI 自动隐藏，不占胶囊与控制台槽位）
python3 -B manage.py init
# 预览扫描结果不写入 / 非交互脚本直配：
# python3 -B manage.py init --dry-run
# python3 -B manage.py init --members claude,codex --pm claude

# 2. 环境体检 & 全量自检（仅校验你已启用的 CLI，开箱即绿灯）
python3 -B manage.py doctor --json
python3 -B manage.py check --json

# 3. 查看当前实时 PM、团队成员可用性、冷却与路由推荐
python3 -B manage.py status --json

# 4. 安装可选 [mcp] 依赖并启动本机 HTTP MCP 服务（127.0.0.1:8765，供 Web 控制台与胶囊通信）
python3 -m venv tools/.venv
tools/.venv/bin/pip install -e ".[mcp]"
bash tools/restart_cowork_http_mcp.sh

# 5. 打开实时 Web SSE 控制台（在浏览器打开 http://127.0.0.1:8765/dashboard）
python3 -B manage.py ui --open

# 6. 启动原生 macOS 顶部悬浮胶囊 HUD（自动编译并连接 127.0.0.1:8765）
python3 -B manage.py pill start
```

### 3. 团队协作闭环命令

```bash
# 建任务卡（仅生成 tasks/<task_id>/brief.md；按需可用 pm export-thread 导出 thread.md）
python3 -B manage.py pm start \
  --task-id feat-oauth-pkce \
  --task-kind code \
  --goal "实现 OAuth PKCE 令牌刷新与并发锁" \
  --scope "仅修改 src/auth/pkce.py 与 tests/test_pkce.py" \
  --deliverable "PKCE 刷新实现、并发锁与单元测试" \
  --verify "python3 -B manage.py check --json" \
  --stop "不修改无关鉴权模块，不提交或推送远端" \
  --author antigravity \
  --reviewer doubao

# 派单前角色与跨家族硬门禁
python3 -B manage.py gate check-role --author antigravity --reviewer doubao

# 实时监控在途派单 & 需要插手时一键前置打开 Terminal 续接原会话
python3 -B manage.py monitor
python3 -B manage.py resume --task-id feat-oauth-pkce

# 交付前强验任务卡 + 作者日志 + 跨家族只读复核回执
python3 -B manage.py gate check-delivery \
  --task-dir tasks/feat-oauth-pkce \
  --author antigravity \
  --reviewer doubao \
  --author-log tasks/feat-oauth-pkce/author.log \
  --review-file tasks/feat-oauth-pkce/review_doubao.md \
  --task-kind code \
  --task-id feat-oauth-pkce \
  --attempt-id <attempt_id>

# 按需重新生成离线互动图谱（docs/index.html）
python3 -B tools/render_compendium_html.py --out docs/index.html
```

---

## 仓库结构（v3.0 瘦身版）

```text
cowork-compendium/
├── manage.py                       # 统一 CLI 入口（status / pm / gate / quota / monitor / resume / ui / pill / check）
├── config/
│   ├── team.json                   # 9 CLI 成员 + 2 Web 媒体渠道、家族、模型档位、高峰避让窗口、路由与门禁策略（单一事实源）
│   ├── guide.json                  # 团队协作指南与规则元数据
│   └── deepseek_patches/           # 可选推理深度（reasoning effort）配置补丁
├── src/cowork/
│   ├── cli.py / mcp_server.py      # 命令行 & MCP Streamable HTTP / stdio 桥接
│   ├── dispatch.py / router.py     # 统一原生非交互派单、路由评分与按任务选模
│   ├── gate.py / pm.py / reviews.py# 跨家族门禁、任务卡看板与复核回执解析
│   ├── quota.py / provider_quota.py# 跨会话自动冷却、低额度标记、高峰避让与官方额度探针
│   ├── budget.py / sessions.py     # 线程安全 (inode, mtime_ns, size) 内存缓存账本 & 会话绑定
│   ├── monitor.py / terminal.py    # 实时流事件摘要 & macOS Terminal 前置接管
│   ├── dashboard.py / dashboard.html# 零构建实时 Web SSE 控制台
│   ├── adapters/                   # 9 成员插件适配器（antigravity / claude / codex / deepseek / doubao / codebuddy / aws_quick / grok / gemini_pi）
│   └── pill/
│       ├── CoWorkPill.swift        # 原生 Swift 6 + SwiftUI 顶部悬浮胶囊（折纸飞机 / 气泡 / 详情卡 / 24h 图表）
│       ├── manager.py              # 胶囊指纹构建、启停与开机自启管理
│       └── assets/                 # 胶囊成员标识图标素材
├── docs/
│   ├── index.html                  # 可离线打开的互动团队图谱
│   ├── vendor/
│   │   └── mermaid.min.js          # 本地离线 Mermaid 渲染脚本（唯一保留副本）
│   └── assets/
│       ├── members/                # 9 枚极简几何单色线描 SVG
│       └── showcase/               # v3.0 高清截图、动态 GIF 与 1080p 演示视频
├── tools/
│   ├── restart_cowork_http_mcp.sh  # 本机 HTTP MCP 服务启停脚本
│   ├── render_compendium_html.py   # 互动团队图谱生成器
│   ├── sync_code_first_skill.py    # 团队路由区块自动同步工具
│   └── audit_public_repo.py        # 公开仓库自动化脱敏强门禁脚本
├── tests/                          # 495 项单元与集成测试（含脱敏门禁与 Swift 6 编译校验）
└── *.template.md / FAQ.md          # 可直接复用的 SOP / 团队档案 / 任务留痕模板
```

---

## 文档与模板

- **新手与协作规范**：[`SOP.template.md`](SOP.template.md) · [`Team.template.md`](Team.template.md) · [`PROJECTS.template.md`](PROJECTS.template.md) · [`GLOBAL_RULE.snippet.md`](GLOBAL_RULE.snippet.md) · [`FAQ.md`](FAQ.md)
- **功能索引与变更日志**：[`references/feature-map.md`](references/feature-map.md) · [`CHANGELOG.md`](CHANGELOG.md)
- **脱敏说明**：本仓库公开版本已彻底剥离个人路径、账号凭据、私域业务项目与真实消费数据；截图、GIF 与视频均基于独立隔离的本地演示服务录制。

## License

[MIT](LICENSE)
