# 中台派单与门禁实操避坑（code-first-ops 参考）

## 1. `dispatch_deepseek` 参数与短回复日志落盘
- **首参名是 `task`，不是 `prompt`**：Python 调用签名为 `dispatch_deepseek(task, cwd=..., author=..., task_kind=..., task_profile=..., task_id=..., terminal=False)`，`timeout_sec` 保持默认 `None`，避免人为短超时中断正常推理。
- **返回纯 `str` 且短回复未必新建 `.log`**：对比调用前后 `state/logs/dispatch-deepseek-*.log` 时，若第二轮闭环复核等短回复未生成新日志文件（`NEW_LOGS: []`），必须直接将返回值 `out` 原文落盘或追加至任务目录 `review-deepseek.md`，切勿误判为调用失败或漏存终轮 `VERDICT: PASS`。

## 2. `gate check-delivery` 常见拒收避坑
- **`--verify-evidence` 必须是纯净 JSON 对象文件**：不得把 stdout/stderr 混杂前置日志行（如进度提示或文本头）的输出文件直接传入，否则会被判定为非合法 JSON 对象而拒收并记失败尝试；请传入 CLI/测试直接生成的干净 `.json` 报告。
- **PM 临时直接接手模式下**：可省略 `--attempt-id`，但仍必须传入真实落盘的 `--author-log`、跨家族只读复核回执 `--review-file` 及必填 `--task-kind`；交付前先确保 `author-log` 与 `review-file` 已同步写入最新产物指纹和闭环修复说明。

## 3. 跨家族闭环复核控轮写法
- 首轮复核提示词明确要求「仅报真实生产/越界/渲染/UI/内存 P0–P1 缺陷并附行号或可复现依据，末尾单独输出 `VERDICT: PASS` 或 `VERDICT: FAIL`」。
- 修复后第 2 轮仅要求逐条核验上轮缺口是否闭环、不再扩大范围，以高信噪比快速收敛。
