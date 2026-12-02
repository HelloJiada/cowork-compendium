# 任务留痕目录

中型或大型协作任务各建一个独立目录，建议命名为 `YYYY-MM-DD-<task-slug>/`。开始派单前填写 `brief.md`；全过程按时间更新 `thread.md`；结束时整理 `report.md`。视觉与交互类任务另需在本目录写 `visual_spec.md`（模板：`tasks/visual_spec.template.md`），实机截图放 `preview/`，熔断任务的现场快照放 `aborted/`。

```text
tasks/
├── README.md                    # 本说明
├── visual_spec.template.md      # 视觉基线模板（视觉/交互类任务用）
└── YYYY-MM-DD-<task-slug>/
    ├── brief.md                 # 目标、范围、验收标准、禁止项、分工
    ├── thread.md                # 派单、成员原始回复、只读审查意见
    ├── report.md                # 结论、分工与产物、验证、未覆盖项
    ├── visual_spec.md           # 可选：视觉基线（视觉/交互类任务）
    ├── review_<成员>.md          # 可选：独立审查意见原文
    ├── preview/                 # 可选：最小切片与终版实机截图
    └── aborted/                 # 可选：熔断/中止时的现场快照
```

## brief.md 模板

```markdown
# 任务简报：<任务简称>

- 目标：
- 范围与边界：
- 验收标准：
- 禁止项：
- 路由判断与依据：个人 / 团队
- 分工：
```

## thread.md 模板

```markdown
# 协作对话流

按时间追加派单内容、成员原始回复、失败与换人记录、审查意见和修复反馈。保留必要上下文，移除秘密与个人信息。
```

## report.md 模板

```markdown
# 交付报告

- 口径：个人建议 / 团队合议（参与成员）
- 结论：
- 分工与记录：
- 验证证据：
- 未覆盖项 / 待决事项：
```

## visual_spec.md（视觉/交互类任务）

复制 `tasks/visual_spec.template.md` 到任务目录，填写画布与比例、关键视口/机位、色板与材质、光照、构图要求、参考锚定物、交互与动效、明确禁止项与验收证据清单。它是第 6 节视觉门禁的对照标准：没有它，`VISUAL-PASS` 没有依据。

`preview/` 存放实机截图与交互证据（逐帧序列、录屏、自动化用例记录）；`aborted/` 存放熔断或中止时的现场快照，用于事后追溯，不得覆盖他人已有的改动。

## 不要写入的内容

不要把凭据、个人标识、内部路径或未经授权的业务资料写入留痕文件。仓库根目录 `.gitignore` 默认忽略日期任务目录，公开仓库只保留本说明文件与 `visual_spec.template.md`。
