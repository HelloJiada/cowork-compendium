# 协作入口

进入本仓库先读 `.agents/skills/code-first-ops/SKILL.md`。实际 PM 完全由当前主会话入口（`sessions claim` / `COWORK_ACTIVE_PM`）按 `pm_by_main_cli` 动态确定，**无静态默认 PM 兜底**（`antigravity` 为桌面端 PM，`agy` 对应独立执行位 `agy_worker`）。PM 严格不直接主写，仅在找不到任何可用执行成员时凭 `fallback_reason + fallback_evidence` 紧急兜底。用户当次要求优先。

- 先明确要交付的结果、现有证据和判定标准。低风险的确定性工作直接做。避免让用户重复确认已经授权的步骤。
- 团队任务由 PM 用 `python3 -B manage.py pm start --help` 所列字段建卡，已有卡直接续用。PM 自己负责填卡、派单、检查和返修。查实时可用性，参考 team.json 的 channel_routing 分工。主会话不自调，团队产物须独立跨家族复核。
- 派单传相同 task_id，背景只给必要切片。用 `read_job` 追踪异步结果，配合 `python3 -B manage.py pm board --task-id <编号>` 看进度。stopped 只代表阶段结果。遵循 `config/team.json` 的 `fix_on_error`（遇错先修）原则：成员遇脚本、超时或工具异常须先定位根因并修复，严禁绕开成员直接换人；仅在成员已停用（`paused`）或额度冷却中（`cooldown`）时，经 `python3 -B manage.py gate check-skip --member <成员>` 校验后才可跳过。重复失败没有新证据时，先诊断根因或调整执行方案。
- PM 亲自看产物。核数据要复算，改代码要实测，图看实际渲染，视频看成片，文档看最终渲染结果。保留原文和复核依据。未达标用 `pm reject --task-id <编号> --attempt-id <派单编号> --reason <具体缺口>`，把返修意见带入下一次派单。
- 通过后走 `gate check-delivery`，同时传 task-id 和 attempt-id。看板反映最近一次派单及累计成本，多环节工作须逐项核对，不能从单次通过推断用户认可。交付时给成果、依据、限制及确需用户决定的事项。对外发布、发送和提交按当次授权执行。
