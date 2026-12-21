# The Co-Work Compendium

**简体中文** | [English](README.en.md)

**一套可直接复制的多 AI 协作模板和开源中台：让多个助手按同一套流程拆单、分工、互审、留痕，最后交付一个有据可查的结果。**

不绑定任何具体厂商或模型——工具可插拔，规则不变。

[可视化总览（GitHub Pages）](https://hellojiada.github.io/cowork-compendium/) · [离线页面](docs/index.html)

---

## 它解决什么

同时用几个 AI 干活，通常会在四个地方出问题：

| 常见问题 | 本模板的对策 |
|---|---|
| 谁该做什么没定，任务临时乱派 | **路由硬门禁**：动手前先判个人执行还是团队执行 |
| 两个助手同时改了同一个文件，相互覆盖 | **单写者制**：同一文件同一时间只允许一人写 |
| 审查变成重写，改坏了分不清责任 | **只读互审**：最多两轮，只报 S1/S2 真问题 |
| 结论没有依据，跑没跑过说不清 | **透明留痕 + 机检验收**：派单、原始回复、审查意见全部落 `thread.md` |

## 核心机制

- **路由硬门禁** — 新任务、以及改变目标/范围/做法的指令，先判断个人执行还是团队执行，再动工具。个人执行须同时满足：目标明确、动作确定且返工成本低、无对外影响。
- **六步闭环** — 拆单 → 派单 → 执行 → 只读互审 → 透明留痕与机检验收 → 精炼交付。
- **单写者制** — 并行任务先划清文件边界，同一文件同一时间只有一名成员写入。
- **活性约定** — 派单写明回执要求、完成预期，以及**探活方式与安全隔离方式**。没有回应只等于「未确认收到」，不等于没在执行：先探活，且在确认原写者已停止或写入已核验隔离之前，只准备独立副本，不把同一目标交给第二个写者。
- **熔断与写锁回收** — 中止声明不等于撤销写权限。接管前须确认原写者已停止、或写入权限/工作副本已核验隔离；快照与清理必须保留既有改动，不覆盖他人已完成的工作。
- **审查有界** — 最多两轮只读互审，只报 S1/S2 真问题，由原执行人修复。
- **视觉门禁** — 先定视觉锚点（`visual_spec.md`）→ 审最小可渲染切片的实机图 → 双绿灯终验。涉及交互或动效时，除证据外还须证明结果符合验收标准。
- **失败换人（带隔离前置）** — 成员调用失败一次即换人，不在同一个报错上反复重试；但换人前须确认原执行者已停止、或写入权限/工作副本已核验隔离，未达成前只准备独立副本，不并发接管同一目标（细节见 SOP「熔断与写锁回收」）。
- **口径声明** — 每次交付开篇注明「个人建议」还是「团队合议」，并如实报告验证结果。
- **红绿灯边界** — 绿灯按既定范围执行；黄灯先给结论、选项和推荐，等决策；红灯须获得当次明确同意。
- **暂停即停** — 收到暂停指令立即停手、保留现状。
- **成员可插拔** — 按任务性质与当前可用性选择成员，职责不固定绑定到某个工具。

## 快速开始

1. 把本仓库的文件复制进你自己的协作仓库根目录。
2. 按需填写 `Team.template.md`（成员与通道）和 `PROJECTS.template.md`（项目登记）；把 `SOP.template.md` 作为流程基线。
3. 把 `GLOBAL_RULE.snippet.md` 的内容加入你常用助手的全局规则文件（如 `AGENTS.md`、`CLAUDE.md` 之类），让规则在每次会话都生效。
4. 开始一个中型或大型任务时，按 `tasks/README.md` 建日期任务目录，先写 `brief.md`，再派单、留痕、验收、交付。视觉与交互类任务另需先写 `visual_spec.md`（模板：`tasks/visual_spec.template.md`）再开工。

完整的端到端示例（一个真实形状的功能任务怎么从头走到尾）和新手最常见的 10 个坑，见 **[FAQ.md](FAQ.md)**。

## 运行开源中台

在仓库根目录用 Python 3.10+ 查看团队、路由和门禁。核心 CLI 无第三方依赖。

```bash
python3 -B manage.py status --json
python3 -B manage.py guide --json
python3 -B manage.py gate check-role --author claude --reviewer deepseek
```

- [`src/cowork/`](src/cowork/) 实现配置校验、任务分类与路由、派单、PM 看板、会话绑定、额度与缓存。[`manage.py`](manage.py) 是本地 CLI 入口。
- [`gate.py`](src/cowork/gate.py) 和 [`dispatch.py`](src/cowork/dispatch.py) 执行 Code-First 门禁、角色检查和交付证据校验。复核走跨家族只读通道。大米饭使用 `deepseek_ro` 复核，`deepseek_rw` 限通过门禁的代码与脚本任务。
- [`mcp_server.py`](src/cowork/mcp_server.py) 暴露同步派单、异步任务、只读审查和门禁工具。安装可选依赖 `python3 -m pip install -e '.[mcp]'` 后，以 `python3 -B tools/cowork_mcp.py --transport stdio` 接入本地 MCP 客户端。HTTP 入口及工具见 [功能索引](references/feature-map.md)。
- [`config/team.json`](config/team.json) 定义脱敏后的成员、模型、审核家族与路由，[`config/guide.json`](config/guide.json) 提供协作指南。成员默认启用，实际派单需要安装并配置对应 CLI。运行产物保存在 `state/`、`runs/` 等本地目录。

## 可视化总览

直接双击 `docs/index.html` 可离线浏览成员、任务路由、审核机制与模型配置。页面随附 SVG 和 Mermaid。部署 GitHub Pages 时选择分支的 `/docs` 目录作为来源。

```bash
python3 -B tools/sync_code_first_skill.py
python3 -B tools/render_compendium_html.py --out docs/index.html
```

公开页面由仓库配置生成，排除本机会话和额度状态。

## 目录结构

```text
.
├── README.md                  # 本文件（简体中文）
├── README.en.md               # 英文版说明（English）
├── FAQ.md                     # 5 分钟实战案例 + 10 个避坑 FAQ
├── SOP.template.md            # 协作规程模板（六步闭环、红绿灯、留痕）
├── Team.template.md           # 团队成员与通道模板（占位符填写）
├── PROJECTS.template.md       # 项目登记模板
├── GLOBAL_RULE.snippet.md     # 可粘贴进全局规则文件的精简片段
├── manage.py                  # CLI 入口
├── src/cowork/                # 协作中台、Code-First 门禁和 MCP Server
├── config/                    # 成员、路由、指南和 DeepSeek 配档
├── .agents/skills/            # Code-First 协作技能
├── references/                # 功能与入口索引
├── tools/                     # MCP 启动、配置同步和页面生成
├── tests/                     # 单元测试
├── docs/                      # GitHub Pages 与离线资源
├── CONTRIBUTING.md            # 参与贡献的方式与要求
├── CHANGELOG.md               # 版本变更记录
├── LICENSE                    # MIT
├── .gitignore
└── tasks/
    ├── README.md              # 任务留痕目录规范（brief / thread / report / visual_spec 模板说明）
    └── visual_spec.template.md # 视觉基线模板（视觉与交互类任务）
```

## 别把私人日志推到公开仓库

`.gitignore` 默认忽略 `tasks/20*`，只保留 `tasks/README.md`。但它**不会**忽略已经被跟踪的历史文件：把本模板套用到已有仓库时，发布前先自查：

```bash
git ls-files 'tasks/20*'
```

有输出说明这些文件已被 Git 跟踪，先审查再用 `git rm --cached -r` 取消跟踪；若敏感信息已进入提交历史，须单独重写历史后再公开。

模板里所有方括号内容（如 `[成员名称]`、`[项目代号]`）都是使用者填写项。**不要把凭据、个人标识、私有路径或业务数据写进公开文件。**

## 参与贡献

欢迎 Issue 与 Pull Request。提交前请先读 [CONTRIBUTING.md](CONTRIBUTING.md)——尤其是脱敏要求与占位符约定。

## License

[MIT](LICENSE) © 2026 HelloJiada
