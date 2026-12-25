"""Shared provider-adapter protocol base and stateless helpers.

This module deliberately never imports :mod:`cowork.dispatch` so adapters can
be imported on their own without creating a circular dependency.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Sequence

from .. import sessions as sessions_module
from ..config import expand_path
from ..taxonomy import (
    EFFORT_ORDER,
    TaskKind,
    effort_rank,
    get_model_capability,
    resolve_effort_with_clamp,
    validate_model_capability,
    validate_prompt_budget,
)

logger = logging.getLogger("cowork.dispatch")
SUMMARY_MAX_CHARS = 160
_SESSION_ID_KEYS = (
    "session_id", "thread_id", "conversation_id", "sessionId", "sessionID",
    "conversationId", "threadId",
)


# ---------------------------------------------------------------------------
# Cross-protocol stateless utilities
# ---------------------------------------------------------------------------

def clean_summary(text: Any, *, max_chars: int = SUMMARY_MAX_CHARS) -> str | None:
    if not isinstance(text, str):
        return None
    collapsed = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if not collapsed:
        return None
    if len(collapsed) > max_chars:
        collapsed = collapsed[: max_chars - 1].rstrip() + "…"
    return collapsed


def extract_event_text(value: Any, *, depth: int = 0) -> str:
    if depth > 4 or value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "content", "message", "result", "response", "delta", "summary", "last_agent_message"):
            if key in value:
                found = extract_event_text(value[key], depth=depth + 1)
                if found:
                    return found
        return ""
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                kind = item.get("type")
                if kind in ("tool_use", "tool_call", "function_call"):
                    name = item.get("name") or item.get("tool_name")
                    if isinstance(name, str) and name:
                        parts.append(f"tool:{name}")
                        continue
                if kind in ("tool_result",):
                    continue
            text = extract_event_text(item, depth=depth + 1)
            if text:
                parts.append(text)
        return " ".join(parts)
    return ""


def extract_session_id(
    obj: dict[str, Any],
    *,
    allow_session_type_id: bool = False,
    sessions: Any = None,
) -> str | None:
    is_valid = (sessions or sessions_module).is_valid_session_id
    for key in _SESSION_ID_KEYS:
        value = obj.get(key)
        if is_valid(value):
            return value
    if allow_session_type_id and obj.get("type") == "session":
        value = obj.get("id")
        if is_valid(value):
            return value
    for key in ("data", "thread", "conversation", "session", "message", "result"):
        nested = obj.get(key)
        if isinstance(nested, dict):
            for ident_key in _SESSION_ID_KEYS + ("id",):
                value = nested.get(ident_key)
                if is_valid(value):
                    return value
    return None


def summarize_stream_json_event(obj: dict[str, Any]) -> str | None:
    """Summarize stream-json NDJSON events shared by grok/doubao/codebuddy."""
    kind = str(obj.get("type") or "")
    subtype = obj.get("subtype")
    subtype_text = subtype.strip() if isinstance(subtype, str) else ""
    if kind == "system":
        model = obj.get("model")
        if subtype_text == "init":
            return f"system:init {model}" if isinstance(model, str) and model else "system:init"
        return f"system:{subtype_text}" if subtype_text else "system"
    if kind == "thinking":
        for key in ("text", "thinking", "delta", "content"):
            text = extract_event_text(obj.get(key))
            if text:
                return text
        return f"thinking:{subtype_text}" if subtype_text else "thinking"
    if kind == "tool_call":
        tool = obj.get("name") or obj.get("tool") or obj.get("tool_name")
        if isinstance(tool, dict):
            tool = tool.get("name")
        if isinstance(tool, str) and tool.strip():
            return f"tool:{tool.strip()}"
        return "tool_call"
    if kind == "assistant":
        message = obj.get("message")
        text = extract_event_text(message) if message is not None else ""
        if not text:
            text = extract_event_text(obj.get("text"))
        return text or "assistant"
    if kind == "result":
        if obj.get("is_error") is True:
            detail = (
                obj.get("error")
                or obj.get("message")
                or obj.get("result")
                or obj.get("text")
            )
            return extract_event_text(detail) or "result:error"
        text = extract_event_text(obj.get("result")) or extract_event_text(obj.get("text"))
        if text:
            return text
        return f"result:{subtype_text}" if subtype_text else "result"
    if kind == "error":
        return (
            extract_event_text(obj.get("error"))
            or extract_event_text(obj.get("message"))
            or "error"
        )
    text = extract_event_text(obj)
    if text:
        return text
    return kind or None

def jsonl_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    rows.append(event)
    except OSError:
        return []
    return rows


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("text", "output_text", "input_text"):
            value = block.get("text")
            if isinstance(value, str) and value.strip():
                parts.append(value)
    return "\n".join(parts).strip()


def squash_text(text: Any) -> str:
    return " ".join(str(text or "").split())


def prompt_matches(text: Any, prompt_squash: str) -> bool:
    return bool(prompt_squash) and prompt_squash in squash_text(text)


def strict_resume_error(session_id: str, reason: str) -> str:
    return f"任务会话 {session_id} 续接失败：{reason}；如需另起，请传 fresh_session=True"


def check_budget(effort: Any) -> None:
    if isinstance(effort, str) and effort.strip().lower() in ("xhigh", "max"):
        raise ValueError("中台不支持 xhigh/max 授权验证，请由用户在主会话手动选择")


def route_reason(
    *,
    explicit_effort: str | None,
    adaptive: tuple[str, str] | None,
    clamp_info: dict[str, Any] | None,
    task_profile: str | None,
    difficulty: str | None,
    risk: str | None,
    model_explicit: bool,
    non_reasoning: bool,
) -> str:
    if non_reasoning:
        return "non_reasoning"
    if explicit_effort is not None:
        return "explicit"
    if adaptive is not None:
        return "adaptive:" + adaptive[1]
    if clamp_info:
        return f"clamped:{clamp_info['requested']}->{clamp_info['effective']}"
    if model_explicit or any(value is not None for value in (task_profile, difficulty, risk)):
        return "explicit"
    return "preset"


def worker_route(
    cfg, task_kind, model, options, *, explicit_effort=None, adaptive_effort=None, is_pm=False,
):
    """Resolve worker model/effort from code-declared model capabilities."""
    profile = options["task_profile"]
    if task_kind == TaskKind.DETERMINISTIC.value or profile == "local":
        raise ValueError("固定工作请使用本地脚本 local_script，不派模型")
    profiles = cfg.get("task_profiles", {})
    if "task_profiles" in cfg and not (is_pm and profile is None):
        if not isinstance(profile, str) or not profile.strip() or profile not in profiles:
            raise ValueError(
                f"必须显式传入有效的 task_profile，收到 {profile!r}。"
                f"该成员支持的 task_profiles: {', '.join(profiles)}"
            )
        check_budget(explicit_effort)
        if model is not None or explicit_effort is not None:
            raise ValueError("禁止手动指定 model / effort，请通过 task_profile 使用 team.json 中的配方")
    elif profile is not None:
        raise ValueError(f"未知 task_profile: {profile!r}")
    failures = options["same_hypothesis_failures"]
    if type(failures) is not int or failures < 0:
        raise ValueError("same_hypothesis_failures 必须为非负整数")
    if failures >= 2:
        raise ValueError("同一假设失败两次，请停止并重新分析")
    for key in ("long_context", "reasoning_insufficient"):
        if not isinstance(options[key], bool):
            raise ValueError(f"{key} 必须为布尔值")
    levels = ("low", "medium", "high", "xhigh", "max")
    for key in ("difficulty", "risk"):
        if options[key] is not None and options[key] not in levels:
            raise ValueError(f"{key} 必须为 {levels} 之一")
    defaults = profiles.get(profile, {})
    base = (
        defaults.get("model")
        or cfg.get("model_by_task_kind", {}).get(task_kind, cfg.get("default_model"))
        or cfg.get("fixed_model")
    )
    selected_model = model if model is not None else base
    if not isinstance(selected_model, str) or not selected_model.strip():
        raise ValueError(f"无法解析成员模型: {selected_model!r}")
    selected_model = selected_model.strip()
    if options["long_context"]:
        variants = cfg.get("long_context_models", {})
        if selected_model not in variants and selected_model not in variants.values():
            raise ValueError(f"模型不支持 long_context: {selected_model!r}")
        selected_model = variants.get(selected_model, selected_model)
    cap = validate_model_capability(selected_model, task_kind=task_kind)
    if explicit_effort is not None:
        return selected_model, None, None
    if not cap.reasoning or not cap.supported_effort_levels:
        if options["difficulty"] is not None or options["risk"] is not None:
            raise ValueError(f"模型 {selected_model} 为非推理模型，不支持思考深度参数")
        if profile is not None and defaults.get("effort") is not None:
            raise ValueError(f"模型 {selected_model} 为非推理模型，不支持 task_profile={profile} 的思考深度")
        return selected_model, None, None
    profile_effort = defaults.get("effort") if profile is not None else None
    # A task kind must never silently raise the selected profile's effort.
    task_effort = cfg.get("effort_by_task_kind", {}).get(task_kind) if profile is None else None
    if adaptive_effort is not None and profile is None:
        task_effort = adaptive_effort
    candidates = [
        value for value in (options["difficulty"], profile_effort, task_effort, options["risk"])
        if value is not None
    ]
    requested = max(candidates, key=effort_rank) if candidates else None
    allowed = tuple(cfg.get("worker_effort_levels", cfg["effort_levels"]))
    effective, clamped_from = resolve_effort_with_clamp(cap, requested, allowed)
    escalate = failures == 1 and options["reasoning_insufficient"]
    if escalate and effective is not None:
        usable = [
            level for level in EFFORT_ORDER
            if level in cap.supported_effort_levels and level in allowed
        ]
        index = usable.index(effective)
        if index + 1 < len(usable):
            effective = usable[index + 1]
    clamp_info = {"requested": clamped_from, "effective": effective} if clamped_from else None
    return selected_model, effective, clamp_info


# ---------------------------------------------------------------------------
# Adapter base
# ---------------------------------------------------------------------------

class ProviderAdapter(ABC):
    protocol: str = ""
    session_glob_pattern: str | None = None
    needs_fresh_session_id = False
    uses_output_file = False
    appends_session_suffix = False
    persists_failed_session_id = False
    supports_auto_recovery = False
    requires_resume_file = False
    uses_parsed_context_tokens = False
    uses_pi_session_key = False

    # -- command construction ------------------------------------------------
    @abstractmethod
    def build_headless_command(self, *args: Any, **kwargs: Any) -> tuple[list[str], dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def build_interactive_command(
        self,
        *,
        executable: str | None,
        meta: dict[str, Any],
        cwd: str,
        session_id: str,
        resume: bool = False,
        resume_file: Path | None = None,
    ) -> str:
        raise NotImplementedError

    # -- session discovery ---------------------------------------------------
    def _session_candidates(self, session_id: str, entry: dict[str, Any] | None) -> list[Path]:
        candidates: list[Path] = []
        if isinstance(entry, dict) and isinstance(entry.get("session_file"), str) and entry["session_file"]:
            candidates.append(Path(entry["session_file"]))
        if self.session_glob_pattern:
            candidates.extend(Path.home().glob(self.session_glob_pattern.format(session_id=session_id)))
        return candidates

    def find_session_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        *,
        sessions: Any = None,
    ) -> Path | None:
        (sessions or sessions_module).validate_session_id(session_id)
        matches: list[Path] = []
        for path in self._session_candidates(session_id, entry):
            try:
                if path.is_file():
                    matches.append(path.resolve())
            except OSError:
                continue
        return matches[0] if matches else None

    def find_resume_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        cwd: str | None = None,
        *,
        sessions: Any = None,
    ) -> Path | None:
        return self.find_session_file(session_id, entry, sessions=sessions)

    # -- headless output parsing ---------------------------------------------
    def parse_headless_output(
        self,
        stdout_text: str,
        *,
        output_file: str | None = None,
        sessions: Any = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def parse_timeout_output(
        self,
        stdout: Any,
        *,
        output_file: str | None = None,
        sessions: Any = None,
    ) -> dict[str, Any]:
        return {}

    # -- live monitor event summarization ------------------------------------
    def extract_session_id(self, obj: dict[str, Any], *, sessions: Any = None) -> str | None:
        return extract_session_id(obj, sessions=sessions)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        return extract_event_text(obj) or None

    # -- headless command hooks ---------------------------------------------
    def uses_model_suffix_effort(self, spec: dict[str, Any]) -> bool:
        return False

    def adjust_effort_selection(
        self,
        *,
        spec: dict[str, Any],
        cli_cfg: dict[str, Any],
        selected: str,
        model_meta: str,
        flags: list[str],
        selected_model_id: str | None,
        model_explicit: bool,
        norm_effort: str | None,
    ) -> tuple[str, str, list[str], str | None]:
        return selected, model_meta, flags, selected_model_id

    def build_scope_flags(
        self,
        *,
        spec: dict[str, Any],
        member: str,
        add_dirs: Sequence[str | Path] | None,
        allowed_tools: Sequence[str] | None,
        expand_path_fn: Callable[[str | None], str | None] = expand_path,
    ) -> list[str]:
        for name, values in (("add_dirs", add_dirs), ("allowed_tools", allowed_tools)):
            if values is not None and (isinstance(values, (str, bytes)) or not isinstance(values, Sequence)):
                raise ValueError(f"{name} 必须是序列")
        if (add_dirs or allowed_tools) and spec["member_id"] != "claude":
            raise ValueError(f"成员 {member} 不支持 add_dirs 或 allowed_tools")
        return []

    def build_attach_flags(
        self,
        *,
        attach_paths: Sequence[str | Path] | None = None,
        expand_path_fn: Callable[[str | None], str | None] | None = None,
    ) -> list[str]:
        if attach_paths is None:
            return []
        if isinstance(attach_paths, (str, bytes)) or not isinstance(attach_paths, Sequence):
            raise ValueError("attach_paths 必须是路径序列")
        if len(attach_paths) > 0:
            raise ValueError(f"成员协议 {self.protocol!r} 不支持 attach_paths 附件上传")
        return []

    def session_parts(
        self,
        *,
        session: dict[str, Any],
        spec: dict[str, Any],
        base_args: list[str],
        sessions: Any = None,
    ) -> tuple[list[str], list[str], list[str]]:
        raise NotImplementedError

    def update_command_prompt(
        self,
        command: list[str],
        *,
        executable: str | None = None,
        prompt: str | None = None,
    ) -> list[str]:
        """In-place update executable and/or prompt in an assembled command."""
        if executable is not None and command:
            command[0] = executable
        if prompt is not None and command:
            command[-1] = prompt
        return command

    def assemble_command(
        self,
        *,
        executable: str,
        base_args: list[str],
        flags: list[str],
        session_flags: list[str],
        prompt: str,
        session_protocol: str | None = None,
    ) -> list[str]:
        command = [executable] + list(base_args) + list(flags) + list(session_flags)
        if any(
            arg == option or arg.startswith(option + "=")
            for arg in command[1:]
            for option in ("--allowedTools", "--add-dir")
        ):
            command.append("--")
        return command + [prompt]


def _adapter_for_protocol(protocol: str, default: ProviderAdapter) -> ProviderAdapter:
    try:
        from . import get_adapter
        return get_adapter(protocol)
    except Exception:
        return default


def build_cli_command_pipeline(
    adapter: ProviderAdapter,
    member: str,
    prompt: str,
    executable: str,
    model: str | None = None,
    effort: str | None = None,
    *,
    spec: dict[str, Any],
    task_kind: str | None = None,
    session: dict[str, Any] | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    attach_paths: Sequence[str | Path] | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    sessions: Any = None,
    expand_path_fn: Callable[[str | None], str | None] = expand_path,
) -> tuple[list[str], dict[str, Any]]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串，且不能仅包含空白字符")
    if prompt.lstrip().startswith("-"):
        raise ValueError("prompt 不能以 '-' 开头（忽略前导空白），以防注入 CLI 选项")

    sessions_mod = sessions or sessions_module
    cli_cfg = spec["cli_cfg"]
    options = spec.get("worker_options") or dict(
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )
    model_explicit = model is not None
    worker_route_enabled = not spec.get("is_pm") and "task_profiles" in cli_cfg
    if not worker_route_enabled:
        check_budget(effort)
    clamp_info = None
    worker_effort = None
    if worker_route_enabled:
        model, worker_effort, clamp_info = worker_route(
            cli_cfg, task_kind, model, options, explicit_effort=effort,
        )
    elif any(v is not None for v in (task_profile, difficulty, risk)) or long_context or reasoning_insufficient or same_hypothesis_failures:
        raise ValueError("细分路由参数仅适用于非 PM 成员")
    is_dynamic_model = bool(cli_cfg.get("dynamic_model"))
    is_dynamic_effort = bool(cli_cfg.get("dynamic_effort", is_dynamic_model))

    if not is_dynamic_model and model_explicit:
        raise ValueError(f"成员 {member} 的模型已固定，不允许动态指定 model")
    if not is_dynamic_effort and effort is not None:
        raise ValueError(f"成员 {member} 的思考等级已固定，不允许动态指定 effort")

    flags: list[str] = []
    always_emit = bool(cli_cfg.get("always_emit_defaults", False))
    selected_model_id: str | None = None
    selected = ""

    if is_dynamic_model and "allowed_models" in cli_cfg:
        routed_model = cli_cfg["model_by_task_kind"].get(task_kind) if model is None else None
        selected_model = (routed_model or cli_cfg["default_model"]) if model is None else model
        if not isinstance(selected_model, str) or selected_model.strip() not in cli_cfg["allowed_models"]:
            raise ValueError(f"无效的模型: {selected_model!r}")
        model_meta = selected_model.strip()
        selected_model_id = model_meta
        flags.extend([cli_cfg.get("model_flag", "--model"), model_meta])
    elif is_dynamic_model:
        model_map: dict[str, str] = cli_cfg.get("model_map") or {}
        norm_model = None
        if model is not None:
            if not isinstance(model, str) or not (norm_model := model.strip().lower()) or norm_model not in model_map:
                raise ValueError(f"无效的模型别名: {model!r}")
        default_model = cli_cfg.get("default_model", "sonnet")
        default_actual = model_map.get(default_model, default_model)
        if norm_model is not None or always_emit:
            selected_alias = norm_model or default_model
            flags.extend([
                cli_cfg.get("model_flag", "--model"),
                model_map.get(selected_alias, selected_alias) if cli_cfg.get("model_pass_actual", False) else selected_alias,
            ])
        model_meta = f"{norm_model} ({model_map[norm_model]})" if norm_model else f"default ({default_model} / {default_actual})"
        selected_model_id = model_map.get(norm_model or default_model, norm_model or default_model)
    elif "fixed_model" in cli_cfg:
        fixed_model = str(cli_cfg["fixed_model"])
        if always_emit:
            flags.extend([cli_cfg.get("model_flag", "--model"), fixed_model])
        model_meta = fixed_model
        selected_model_id = fixed_model
    else:
        model_meta = "default"
        selected_model_id = None

    if selected_model_id is not None:
        validate_model_capability(selected_model_id, task_kind=task_kind)
        validate_prompt_budget(selected_model_id, prompt)

    is_non_reasoning = False
    if is_dynamic_effort:
        effort_levels = tuple(cli_cfg.get("effort_levels") or ())
        norm_effort = None
        if effort is not None:
            if not isinstance(effort, str) or not (norm_effort := effort.strip().lower()) or norm_effort not in effort_levels:
                raise ValueError(f"无效的思考等级: {effort!r}")
        default_effort = cli_cfg.get("default_effort", "medium")
        routed = cli_cfg.get("effort_by_task_kind", {}).get(task_kind) if effort is None else None
        if worker_route_enabled and effort is None:
            routed = worker_effort
        selected = norm_effort or routed or default_effort
        check_budget(selected)
        if selected not in cli_cfg.get("worker_effort_levels", effort_levels):
            raise ValueError(f"不支持的中台思考等级: {selected!r}")
        if adapter.uses_model_suffix_effort(spec):
            selected, model_meta, flags, selected_model_id = adapter.adjust_effort_selection(
                spec=spec, cli_cfg=cli_cfg, selected=selected, model_meta=model_meta,
                flags=flags, selected_model_id=selected_model_id,
                model_explicit=model_explicit, norm_effort=norm_effort,
            )
        is_non_reasoning = (model_meta == "gemini-flash") or (
            selected_model_id is not None
            and not get_model_capability(selected_model_id).reasoning
        )
        if is_non_reasoning:
            if norm_effort:
                raise ValueError(f"{model_meta} 不支持指定 thinking")
        else:
            if selected_model_id is not None:
                validate_model_capability(selected_model_id, effort=selected)
            if not adapter.uses_model_suffix_effort(spec) and (norm_effort or routed or always_emit):
                flags.extend([
                    cli_cfg.get("effort_flag", "--effort"),
                    cli_cfg.get("effort_template", "{effort}").format(effort=selected),
                ])
        source = options["task_profile"] or task_kind
        if routed and clamp_info:
            effort_meta = (
                f"{selected} (clamped:{clamp_info['requested']}->{clamp_info['effective']}; auto:{source})"
            )
        elif routed:
            effort_meta = f"{selected} (auto:{source})"
        else:
            effort_meta = norm_effort or f"default ({default_effort})"
        if is_non_reasoning:
            effort_meta = "unsupported"
        elif adapter.uses_model_suffix_effort(spec) and not routed:
            effort_meta = selected
    elif "fixed_effort" in cli_cfg:
        effort_meta = str(cli_cfg["fixed_effort"])
    else:
        effort_meta = "default"

    meta = {"model": model_meta, "effort": effort_meta}
    if selected_model_id is not None:
        meta["model_id"] = selected_model_id
    if is_dynamic_effort:
        meta["effective_effort"] = None if is_non_reasoning else selected
    elif "fixed_effort" in cli_cfg:
        meta["effective_effort"] = str(cli_cfg["fixed_effort"])
    meta["route_reason"] = route_reason(
        explicit_effort=effort if is_dynamic_effort else None,
        adaptive=None,
        clamp_info=clamp_info if is_dynamic_effort else None,
        task_profile=options["task_profile"],
        difficulty=options["difficulty"],
        risk=options["risk"],
        model_explicit=model_explicit,
        non_reasoning=is_dynamic_effort and is_non_reasoning,
    )
    if clamp_info and is_dynamic_effort:
        meta["effort_requested"] = clamp_info["requested"]
        meta["effort_clamped"] = f"{clamp_info['requested']}->{clamp_info['effective']}"
        logger.info(
            "effort clamped member=%s model=%s requested=%s effective=%s allowed=%s",
            member, model_meta, clamp_info["requested"], clamp_info["effective"],
            cli_cfg.get("worker_effort_levels", cli_cfg.get("effort_levels")),
        )

    flags.extend(adapter.build_scope_flags(
        spec=spec, member=member, add_dirs=add_dirs, allowed_tools=allowed_tools,
        expand_path_fn=expand_path_fn,
    ))
    flags.extend(adapter.build_attach_flags(
        attach_paths=attach_paths,
        expand_path_fn=expand_path_fn,
    ))

    base_args = list(spec["base_args"])
    extra_flags: list[str] = []
    session_flags: list[str] = []
    protocol = session.get("protocol") if isinstance(session, dict) else None
    session_adapter: ProviderAdapter = adapter
    if protocol is not None:
        if protocol not in sessions_mod.SUPPORTED_PROTOCOLS:
            raise ValueError(f"不支持的会话绑定协议: {protocol!r}")
        session_adapter = adapter if protocol == adapter.protocol else _adapter_for_protocol(protocol, adapter)
        base_args, extra_flags, session_flags = session_adapter.session_parts(
            session=session, spec=spec, base_args=base_args, sessions=sessions_mod,
        )
    flags.extend(extra_flags)

    if adapter.protocol == "agy" or protocol == "agy":
        assembler = adapter if adapter.protocol == "agy" else _adapter_for_protocol("agy", adapter)
    else:
        assembler = adapter
    command = assembler.assemble_command(
        executable=executable, base_args=base_args, flags=flags,
        session_flags=session_flags, prompt=prompt, session_protocol=protocol,
    )
    return command, meta
