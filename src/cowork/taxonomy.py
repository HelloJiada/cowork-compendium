"""Code-level taxonomy for Cowork roles, responsibilities and task kinds."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class Role(str, Enum):
    PM = "pm"
    AUTHOR = "author"
    REVIEWER = "reviewer"


@dataclass(frozen=True)
class RoleSpec:
    role: Role
    label: str
    responsibility: str
    duties: tuple[str, ...]
    prohibitions: tuple[str, ...]


ROLE_SPECS: dict[Role, RoleSpec] = {
    Role.PM: RoleSpec(
        role=Role.PM,
        label="项目经理（PM）",
        responsibility="拆单、派单、调度、监活与验收；默认不主写业务改动。",
        duties=(
            "开工先判单兵/团队，写任务卡（目标、边界、验收、禁止项、负责人）",
            "一次只派 1–2 人，先串行、最多并行 2 个，派前做最小探活",
            "复核产物存在、测试真跑过，汇总结论/证据/未覆盖项交付",
        ),
        prohibitions=(
            "默认不得主写业务文件；确需兜底须提供失败事实、fallback 原因与证据",
            "不得替作者 commit/push 或越过门禁执行实现命令",
        ),
    ),
    Role.AUTHOR: RoleSpec(
        role=Role.AUTHOR,
        label="主写者（执行人）",
        responsibility="按任务卡完成实现、写作或调研产出，并交回可验证证据。",
        duties=(
            "按任务卡边界执行；同一文件只由一人写",
            "完成后汇报改动清单/产物路径、验证命令与退出码、未覆盖风险",
            "交回 PM 后接受跨家族只读复核",
        ),
        prohibitions=(
            "未经用户明确同意不得 commit/push",
            "不得越权修改未授权仓库或超出任务卡范围",
        ),
    ),
    Role.REVIEWER: RoleSpec(
        role=Role.REVIEWER,
        label="独立复核人",
        responsibility="以跨家族、只读方式复核作者产物，给出可执行的裁决或缺陷清单。",
        duties=(
            "只读复核；缺陷须附位置、问题、复现命令/证据与实际输出",
            "无实质缺陷仅回复 APPROVE 及简短依据",
        ),
        prohibitions=(
            "不得与作者同家族",
            "不得修改作者文件或越权代写",
        ),
    ),
}


class TaskGroup(str, Enum):
    CODE = "code"
    TEXT = "local_cli"
    WEB_FIRST = "web_first"


class TaskKind(str, Enum):
    CODE = "code"
    SCRIPT = "script"
    DETERMINISTIC = "deterministic"
    RESEARCH = "research"
    PLANNING = "planning"
    WRITING = "writing"
    NOVEL_WRITING = "novel_writing"
    DOC_REVIEW = "doc_review"
    SECOND_OPINION = "second_opinion"
    IMAGE = "image"
    VIDEO = "video"


@dataclass(frozen=True)
class TaskContract:
    deliverables: tuple[str, ...]
    verification: str
    review_required: bool = True
    cacheable: bool = False


@dataclass(frozen=True)
class TaskSpec:
    kind: TaskKind
    group: TaskGroup
    label: str
    responsibility: str
    contract: TaskContract


TASK_SPECS: dict[TaskKind, TaskSpec] = {
    TaskKind.CODE: TaskSpec(
        TaskKind.CODE, TaskGroup.CODE, "代码开发",
        "实现功能、修复缺陷与跨文件改动；执行人落地代码并附验证证据。",
        TaskContract(("改动文件清单", "验证命令与退出码"), "测试/编译通过且改动范围与任务卡一致", True, False),
    ),
    TaskKind.SCRIPT: TaskSpec(
        TaskKind.SCRIPT, TaskGroup.CODE, "脚本",
        "编写或调整自动化脚本与批量处理命令；轻量、可复现。",
        TaskContract(("脚本路径", "运行结果与退出码"), "脚本可重复执行且退出码为 0", True, False),
    ),
    TaskKind.DETERMINISTIC: TaskSpec(
        TaskKind.DETERMINISTIC, TaskGroup.CODE, "固定步骤",
        "确定性本地脚本执行，不走模型；由本地脚本直接完成。",
        TaskContract(("本地脚本输出/退出码",), "本地脚本退出码为 0", False, False),
    ),
    TaskKind.RESEARCH: TaskSpec(
        TaskKind.RESEARCH, TaskGroup.TEXT, "调研",
        "资料检索、事实核验与信息汇总；只读产出结论与来源。",
        TaskContract(("结论", "来源链接/证据"), "来源可复核且与结论对应", True, False),
    ),
    TaskKind.PLANNING: TaskSpec(
        TaskKind.PLANNING, TaskGroup.TEXT, "规划",
        "拆单、方案设计与技术取舍；输出可执行计划或裁决建议。",
        TaskContract(("方案/拆单", "风险与取舍"), "方案包含边界、验收标准与禁止项", True, False),
    ),
    TaskKind.WRITING: TaskSpec(
        TaskKind.WRITING, TaskGroup.TEXT, "写作",
        "通用写作、文案与资料整理（短篇/文档）；默认轻量思考档。",
        TaskContract(("成稿/文案", "字数与格式"), "满足任务卡格式与字数约束", True, False),
    ),
    TaskKind.NOVEL_WRITING: TaskSpec(
        TaskKind.NOVEL_WRITING, TaskGroup.TEXT, "小说创作",
        "小说/长篇叙事创作（连贯性、人物与章节节奏）；默认比通用写作高一档思考深度。",
        TaskContract(("章节成稿", "字数/连续性/风格"), "满足章节字数、设定连续性与风格约束", True, False),
    ),
    TaskKind.DOC_REVIEW: TaskSpec(
        TaskKind.DOC_REVIEW, TaskGroup.TEXT, "文档复核",
        "对文档、方案或任务产物做独立复核与校对；只读。",
        TaskContract(("缺陷清单/裁决建议", "复现证据"), "每条缺陷附位置、问题与复现证据", True, False),
    ),
    TaskKind.SECOND_OPINION: TaskSpec(
        TaskKind.SECOND_OPINION, TaskGroup.TEXT, "独立复核",
        "对关键结论给出第二意见；只读、跨家族。",
        TaskContract(("独立复核结论", "依据"), "结论与依据可追溯且跨家族只读", True, False),
    ),
    TaskKind.IMAGE: TaskSpec(
        TaskKind.IMAGE, TaskGroup.WEB_FIRST, "图片",
        "图像生成与视觉产出；走 Web-first 通道并附回执。",
        TaskContract(("图像文件", "Web 回执"), "有效 Web 回执且视觉验收 VISUAL-PASS", True, False),
    ),
    TaskKind.VIDEO: TaskSpec(
        TaskKind.VIDEO, TaskGroup.WEB_FIRST, "视频",
        "视频生成与视觉产出；走 Web-first 通道且不允许降级。",
        TaskContract(("视频文件", "Web 回执"), "有效 Web 回执且视觉验收 VISUAL-PASS", True, False),
    ),
}

TASK_GROUPS: dict[TaskGroup, tuple[TaskKind, ...]] = {
    TaskGroup.CODE: (TaskKind.CODE, TaskKind.SCRIPT, TaskKind.DETERMINISTIC),
    TaskGroup.TEXT: (
        TaskKind.RESEARCH,
        TaskKind.PLANNING,
        TaskKind.WRITING,
        TaskKind.NOVEL_WRITING,
        TaskKind.DOC_REVIEW,
        TaskKind.SECOND_OPINION,
    ),
    TaskGroup.WEB_FIRST: (TaskKind.IMAGE, TaskKind.VIDEO),
}

EFFORT_ORDER: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def effort_rank(level: str) -> int:
    if level not in EFFORT_ORDER:
        raise ValueError(f"未知思考深度: {level!r}")
    return EFFORT_ORDER.index(level)


LLM_TASK_KINDS = frozenset({
    TaskKind.CODE.value,
    TaskKind.SCRIPT.value,
    TaskKind.RESEARCH.value,
    TaskKind.PLANNING.value,
    TaskKind.WRITING.value,
    TaskKind.NOVEL_WRITING.value,
    TaskKind.DOC_REVIEW.value,
    TaskKind.SECOND_OPINION.value,
})


@dataclass(frozen=True)
class ModelCapability:
    model_id: str
    label: str
    reasoning: bool
    supported_effort_levels: tuple[str, ...]
    context_window: int | None
    max_output_tokens: int | None
    supported_task_kinds: frozenset[str]
    source: str


_GPT_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_GPT_SOURCE = "config/team.json effort_levels + DeepSeek contextTimeline (base 262144 / [1M] 1000000)"
_GEMINI_SOURCE = "pi-gemini-app openai-contract.mjs MODEL_SPECS / REASONING_EFFORT_LEVELS"
_AGY_SOURCE = "antigravity effort-suffixed model names + pi-gemini-app Gemini 4 spec (256000/16384)"
_QUICK_TEXT_KINDS = frozenset(
    {"research", "planning", "writing", "novel_writing", "doc_review", "second_opinion"}
)


def _gpt(model_id: str, label: str, context_window: int) -> ModelCapability:
    return ModelCapability(
        model_id=model_id,
        label=label,
        reasoning=True,
        supported_effort_levels=_GPT_EFFORTS,
        context_window=context_window,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source=_GPT_SOURCE,
    )


def _antigravity(model_id: str, label: str, effort: str) -> ModelCapability:
    return ModelCapability(
        model_id=model_id,
        label=label,
        reasoning=True,
        supported_effort_levels=(effort,),
        context_window=512000,
        max_output_tokens=16384,
        supported_task_kinds=LLM_TASK_KINDS,
        source=_AGY_SOURCE,
    )


MODEL_CAPABILITIES: dict[str, ModelCapability] = {
    "gpt-5-mini": _gpt("gpt-5-mini", "GPT-5 Mini（轻量）", 262144),
    "gpt-5-vision": _gpt("gpt-5-vision", "GPT-5 Vision（视觉）", 262144),
    "gpt-5-vision[1M]": _gpt("gpt-5-vision[1M]", "GPT-5 Vision 1M（视觉长文）", 1000000),
    "gpt-5": _gpt("gpt-5", "GPT-5（日常）", 262144),
    "gpt-5[1M]": _gpt("gpt-5[1M]", "GPT-5 1M（日常长文）", 1000000),
    "gpt-5-pro": _gpt("gpt-5-pro", "GPT-5 Pro（复杂）", 262144),
    "gpt-5-pro[1M]": _gpt("gpt-5-pro[1M]", "GPT-5 Pro 1M（复杂长文）", 1000000),
    "gemini-2.5-flash-lite-low": _antigravity("gemini-2.5-flash-lite-low", "Gemini 2.5 Flash-Lite（低）", "low"),
    "gemini-2.5-flash-lite-medium": _antigravity("gemini-2.5-flash-lite-medium", "Gemini 2.5 Flash-Lite（中）", "medium"),
    "gemini-2.5-flash-low": _antigravity("gemini-2.5-flash-low", "Gemini 2.5 Flash（低）", "low"),
    "gemini-2.5-flash-medium": _antigravity("gemini-2.5-flash-medium", "Gemini 2.5 Flash（中）", "medium"),
    "gemini-2.5-flash-high": _antigravity("gemini-2.5-flash-high", "Gemini 2.5 Flash（高）", "high"),
    "gemini-2.5-pro-medium": _antigravity("gemini-2.5-pro-medium", "Gemini 2.5 Pro（中）", "medium"),
    "gemini-2.5-pro-high": _antigravity("gemini-2.5-pro-high", "Gemini 2.5 Pro（高）", "high"),
    "gemini-2.5-ultra-medium": _antigravity("gemini-2.5-ultra-medium", "Gemini 2.5 Ultra（中）", "medium"),
    "gemini-2.5-ultra-high": _antigravity("gemini-2.5-ultra-high", "Gemini 2.5 Ultra（高）", "high"),
    "gemini-pro": ModelCapability(
        model_id="gemini-pro",
        label="Gemini 2.5 Pro",
        reasoning=True,
        supported_effort_levels=("minimal", "low", "medium"),
        context_window=256000,
        max_output_tokens=16384,
        supported_task_kinds=LLM_TASK_KINDS,
        source=_GEMINI_SOURCE,
    ),
    "gemini-flash": ModelCapability(
        model_id="gemini-flash",
        label="Gemini Auto",
        reasoning=False,
        supported_effort_levels=(),
        context_window=128000,
        max_output_tokens=8192,
        supported_task_kinds=LLM_TASK_KINDS,
        source=_GEMINI_SOURCE,
    ),
    "deepseek-reasoner": ModelCapability(
        model_id="deepseek-reasoner",
        label="DeepSeek Reasoner",
        reasoning=True,
        supported_effort_levels=("off", "low", "high"),
        context_window=1000000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="config/deepseek_patches/{off,low,high}.yml + DeepSeek contextTimeline (deepseek-reasoner 1000000)",
    ),
    "quick-fast": ModelCapability(
        model_id="quick-fast",
        label="AWS Quick 快（≈ GPT-5.2 级快模，2025.12 截断）",
        reasoning=False,
        supported_effort_levels=(),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=_QUICK_TEXT_KINDS,
        source="aws_quick CLI (--mode fast，无思考档位)",
    ),
    "quick-balanced": ModelCapability(
        model_id="quick-balanced",
        label="AWS Quick 均衡（≈ Claude Sonnet 4.5/4.6）",
        reasoning=True,
        supported_effort_levels=("off", "low", "medium", "high"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=_QUICK_TEXT_KINDS,
        source="aws_quick CLI (--mode balanced + --thinking off/low/medium/high)",
    ),
    "quick-smart": ModelCapability(
        model_id="quick-smart",
        label="AWS Quick 智能（≈ Claude Opus 4.5/4.6）",
        reasoning=True,
        supported_effort_levels=("off", "low", "medium", "high"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=_QUICK_TEXT_KINDS,
        source="aws_quick CLI (--mode smart + --thinking off/low/medium/high)",
    ),
    "grok-3": ModelCapability(
        model_id="grok-3",
        label="Grok 3",
        reasoning=True,
        supported_effort_levels=("medium",),
        context_window=256000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="~/.grok/agent-host/models_cache.json (grok-3, 256k, fixed medium)",
    ),
    "Auto": ModelCapability(
        model_id="Auto",
        label="Doubao Auto",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="doubao model list (v2.38.4, Auto id=9, low/medium/high)",
    ),
    "doubao-1.5-pro": ModelCapability(
        model_id="doubao-1.5-pro",
        label="豆包 2.2 Turbo",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="doubao model list (v2.38.4, doubao-1.5-pro, low/medium/high)",
    ),
    "qwen-max": ModelCapability(
        model_id="qwen-max",
        label="Qwen 4 Max (Doubao)",
        reasoning=True,
        supported_effort_levels=("low", "high", "xhigh"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="doubao model list (v2.38.4, qwen-max, low/high/xhigh)",
    ),
    "glm-4-plus": ModelCapability(
        model_id="glm-4-plus",
        label="GLM 5.4 (Doubao)",
        reasoning=True,
        supported_effort_levels=("low", "high", "max"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="doubao model list (v2.38.4, glm-4-plus, low/high/max)",
    ),
    "kimi-k2": ModelCapability(
        model_id="kimi-k2",
        label="Kimi K2 (Doubao)",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high", "xhigh", "max"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="doubao model list (v2.38.4, kimi-k2, low..max)",
    ),
    "deepseek-v3": ModelCapability(
        model_id="deepseek-v3",
        label="DeepSeek V3 (Doubao)",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high", "xhigh", "max"),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="doubao model list (v2.38.4, deepseek-v3, low..max)",
    ),
    "hunyuan-turbo-free": ModelCapability(
        model_id="hunyuan-turbo-free",
        label="CodeBuddy Hunyuan Turbo Free",
        reasoning=True,
        supported_effort_levels=("high",),
        context_window=200000,
        max_output_tokens=None,
        supported_task_kinds=LLM_TASK_KINDS,
        source="codebuddy /model (v2.191.5, hunyuan-turbo-free 0.00x, high)",
    ),
    "imagen-4": ModelCapability(
        model_id="imagen-4",
        label="Imagen 4 (Google Flow)",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high"),
        context_window=None,
        max_output_tokens=None,
        supported_task_kinds=frozenset({"image"}),
        source="Google Flow Web UI (Imagen 4, 1K/2K, low/medium/high)",
    ),
    "imagen-3": ModelCapability(
        model_id="imagen-3",
        label="Imagen 3 (Google Flow)",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high"),
        context_window=None,
        max_output_tokens=None,
        supported_task_kinds=frozenset({"image"}),
        source="Google Flow Web UI (Imagen 3, 1K/2K, low/medium/high)",
    ),
    "imagen-3-fast": ModelCapability(
        model_id="imagen-3-fast",
        label="Imagen 3 Fast (Google Flow)",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high"),
        context_window=None,
        max_output_tokens=None,
        supported_task_kinds=frozenset({"image"}),
        source="Google Flow Web UI (Imagen 3 Fast, 1K/2K, low/medium/high)",
    ),
    "veo-3-flash": ModelCapability(
        model_id="veo-3-flash",
        label="Veo 3 Flash (Google Flow)",
        reasoning=True,
        supported_effort_levels=("low", "medium", "high"),
        context_window=None,
        max_output_tokens=None,
        supported_task_kinds=frozenset({"video"}),
        source="Google Flow Web UI (Veo 3 Flash, 16:9, x1)",
    ),
}


def get_model_capability(model_id: str) -> ModelCapability:
    if not isinstance(model_id, str) or model_id not in MODEL_CAPABILITIES:
        raise ValueError(f"未知模型（未在 MODEL_CAPABILITIES 声明）: {model_id!r}")
    return MODEL_CAPABILITIES[model_id]


def validate_model_capability(
    model_id: str,
    *,
    task_kind: str | None = None,
    effort: str | None = None,
) -> ModelCapability:
    cap = get_model_capability(model_id)
    if task_kind is not None:
        kind = parse_task_kind(task_kind)
        if kind not in (TaskKind.IMAGE, TaskKind.VIDEO) and kind.value not in cap.supported_task_kinds:
            raise ValueError(
                f"模型 {model_id} 不支持任务类型 {kind.value}（支持: {sorted(cap.supported_task_kinds)}）"
            )
    if effort is not None:
        if not cap.reasoning or not cap.supported_effort_levels:
            raise ValueError(f"模型 {model_id} 为非推理模型，不支持思考深度 {effort!r}")
        if effort not in cap.supported_effort_levels:
            raise ValueError(
                f"模型 {model_id} 不支持思考深度 {effort!r}（支持: {list(cap.supported_effort_levels)}）"
            )
    return cap


def resolve_effort_with_clamp(
    cap: ModelCapability,
    requested: str | None,
    allowed: tuple[str, ...] | list[str] | None = None,
) -> tuple[str | None, str | None]:
    """Return (effective_effort, clamped_from). Reject gaps; clamp only above ceiling."""
    if requested is None:
        return None, None
    if not cap.reasoning or not cap.supported_effort_levels:
        raise ValueError(f"模型 {cap.model_id} 为非推理模型，不支持思考深度 {requested!r}")
    efforts = tuple(allowed) if allowed is not None else cap.supported_effort_levels
    usable = [
        level for level in EFFORT_ORDER
        if level in cap.supported_effort_levels and level in efforts
    ]
    if not usable:
        raise ValueError(f"模型 {cap.model_id} 没有可用的思考深度档（支持: {list(cap.supported_effort_levels)}）")
    if requested in usable:
        return requested, None
    requested_rank = effort_rank(requested)
    ceiling = usable[-1]
    if requested_rank > effort_rank(ceiling):
        return ceiling, requested
    raise ValueError(
        f"模型 {cap.model_id} 不支持思考深度 {requested!r}"
        f"（可用: {list(usable)}，模型支持: {list(cap.supported_effort_levels)}）"
    )


def validate_prompt_budget(model_id: str, prompt: str) -> None:
    cap = get_model_capability(model_id)
    if cap.context_window is not None and len(prompt) > cap.context_window:
        raise ValueError(
            f"prompt 长度 {len(prompt)} 超过模型 {model_id} 的上下文窗口预算 {cap.context_window}（保守按 1 字符≈1 token）"
        )


def parse_task_kind(value: Any) -> TaskKind:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("task_kind 必须是非空字符串")
    try:
        return TaskKind(value.strip())
    except ValueError:
        raise ValueError(f"unknown task kind: {value!r}") from None


def known_kinds(group: TaskGroup | str | None = None) -> frozenset[str]:
    if group is None:
        return frozenset(kind.value for kind in TaskKind)
    try:
        target = group if isinstance(group, TaskGroup) else TaskGroup(group)
    except ValueError:
        return frozenset()
    return frozenset(kind.value for kind in TASK_GROUPS[target])


def taxonomy_payload() -> dict[str, Any]:
    return {
        "roles": [
            {
                "role": spec.role.value,
                "label": spec.label,
                "responsibility": spec.responsibility,
                "duties": list(spec.duties),
                "prohibitions": list(spec.prohibitions),
            }
            for spec in ROLE_SPECS.values()
        ],
        "task_groups": {
            group.value: [kind.value for kind in kinds]
            for group, kinds in TASK_GROUPS.items()
        },
        "tasks": [
            {
                "kind": spec.kind.value,
                "group": spec.group.value,
                "label": spec.label,
                "responsibility": spec.responsibility,
                "contract": {
                    "deliverables": list(spec.contract.deliverables),
                    "verification": spec.contract.verification,
                    "review_required": spec.contract.review_required,
                    "cacheable": spec.contract.cacheable,
                },
            }
            for spec in TASK_SPECS.values()
        ],
        "models": [
            {
                "model_id": cap.model_id,
                "label": cap.label,
                "reasoning": cap.reasoning,
                "supported_effort_levels": list(cap.supported_effort_levels),
                "context_window": cap.context_window,
                "max_output_tokens": cap.max_output_tokens,
                "supported_task_kinds": sorted(cap.supported_task_kinds),
                "source": cap.source,
            }
            for cap in MODEL_CAPABILITIES.values()
        ],
    }
