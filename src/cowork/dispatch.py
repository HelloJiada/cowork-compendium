"""Config-driven CLI and DeepSeek dispatcher with integrated gate enforcement.

Scope: keep existing behavior stable and fix bugs. Leave heavyweight scheduling
features to native platforms; prioritize verification CLI and repository guardrails.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Sequence

from .config import DEEPSEEK_PATCH_DIR, ROOT, STATE_DIR, expand_path, load_team, resolve_active_pm, resolve_member_id
from .gate import _check_role, check_dispatch, check_role, evidence, get_kinds, nonempty
from .taxonomy import (
    EFFORT_ORDER,
    TaskKind,
    effort_rank,
    get_model_capability,
    resolve_effort_with_clamp,
    validate_model_capability,
    validate_prompt_budget,
)
from . import budget, cache, quota, router, sessions, terminal as terminal_io

logger = logging.getLogger("cowork.dispatch")

DEFAULT_CWD = str(ROOT)
DEFAULT_MAX_RETURN_CHARS = 1500
DEFAULT_CONTEXT_MAX_CHARS = 12000
WRITE_MEMBERS = frozenset({"claude", "claude_adb", "codex_rw", "deepseek_rw", "antigravity"})
READ_ONLY_MEMBERS = frozenset({"codex_ro", "deepseek", "deepseek_ro"})
READ_ONLY_KINDS = frozenset({TaskKind.DOC_REVIEW.value, TaskKind.SECOND_OPINION.value})
DEEPSEEK_CHANNELS = frozenset({"deepseek_ro", "deepseek_rw"})
_DEEPSEEK_CHANNEL_MODES = {"deepseek_ro": "read-only", "deepseek_rw": "workspace-write"}
_DEEPSEEK_WRITE_TASK_KINDS_FALLBACK = frozenset({TaskKind.CODE.value, TaskKind.SCRIPT.value})
_PI_UNSUPPORTED_NATIVE_TOOL_ERRORS = frozenset({
    "UNSUPPORTED_NATIVE_TOOL_REPORT",
    "UNSUPPORTED_NATIVE_TOOL_EVENT",
})
_PI_RECOVERABLE_ERRORS = frozenset({
    "NATIVE_CONNECTION_FAILED",
    "NATIVE_STREAM_RESET",
    "NATIVE_STREAM_CLOSED_EARLY",
    "NATIVE_FRAME_REJECTED",
}) | _PI_UNSUPPORTED_NATIVE_TOOL_ERRORS
_PI_CONTINUE_PROMPT = "上轮连接中断。请根据同一会话中的原任务和已有结果从断点继续，先核对进度，避免重复已完成的操作。"
_PI_NATIVE_TOOL_CONTINUE_PROMPT = (
    "上一轮触发了不受支持的原生工具。请不要调用内置网页搜索或代码执行等原生工具，"
    "仅使用本地文件与 bash 工具，按同一会话中的原任务和已有结果继续完成当前任务。"
)


def _validate_context_files(context_files: Sequence[str] | None) -> list[str]:
    if context_files is None:
        return []
    if isinstance(context_files, (str, bytes)) or not isinstance(context_files, Sequence):
        raise ValueError("context_files 必须是字符串序列")
    cleaned: list[str] = []
    for item in context_files:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("context_files 每项必须是非空字符串")
        cleaned.append(item.strip())
    return cleaned


def _build_packed_prompt(
    prompt: str,
    *,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    cwd: str = DEFAULT_CWD,
    max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
) -> str:
    files = _validate_context_files(context_files)
    if not files and not include_diff:
        return prompt
    from .cli import pack_context
    packed = pack_context(
        goal=prompt,
        files=files,
        include_diff=bool(include_diff),
        max_chars=max_chars,
        root=Path(cwd),
    )
    return packed["content"]


def _resolve_max_return_chars(override: int | None, team: dict[str, Any] | None) -> int:
    if override is not None:
        if type(override) is not int or override < 0:
            raise ValueError("max_return_chars 必须是非负整数")
        return override
    limits = (team or {}).get("dispatch_limits")
    if isinstance(limits, dict) and limits.get("max_return_chars") is not None:
        val = limits["max_return_chars"]
        if type(val) is int and val >= 0:
            return val
    return DEFAULT_MAX_RETURN_CHARS


def _spill_long_output(
    text: str,
    *,
    label: str,
    max_chars: int,
    log_dir: Path | None = None,
) -> str:
    """Persist oversized CLI output to disk and return a compact summary to protect caller context."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "cli"
    base_dir = Path(log_dir) if log_dir is not None else (STATE_DIR / "logs")
    if base_dir.is_symlink():
        raise ValueError(f"日志目录不能是软链: {base_dir}")
    base_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    log_path = base_dir / f"dispatch-{safe_label}-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:6]}.log"
    if log_path.is_symlink():
        raise ValueError(f"日志路径不能是软链: {log_path}")
    log_path.write_text(text, encoding="utf-8")
    notice = (
        f"\n...\n[已截断：原始输出共 {len(text)} 字符，完整日志已落盘：{log_path}；按需定向 read_file 查看]"
    )
    if max_chars <= len(notice):
        short_notice = f"[已截断:{len(text)}字,日志:{log_path}]"
        return short_notice[:max_chars]
    head_budget = max_chars - len(notice)
    head = text[:head_budget].rstrip()
    return head + notice


def apply_standard_prompt(
    member: str,
    prompt: str,
    *,
    task_kind: str | None = None,
    read_only: bool | None = None,
    skip_standard_prompt: bool = False,
    team: dict[str, Any] | None = None,
) -> str:
    """Prepend or normalize the Code-First complex-task prompt from team.json."""
    if not isinstance(prompt, str) or not prompt.strip():
        return prompt
    if skip_standard_prompt:
        logger.info("standard_prompt member=%s task_kind=%s skipped=true", member, task_kind)
        return prompt
    data = load_team() if team is None else team
    try:
        canonical = resolve_member_id(member, data)
    except ValueError:
        canonical = None
    extra_prefixes = (data.get("dispatch_prompts") or {}).get("member_prefixes")
    if isinstance(extra_prefixes, dict) and canonical:
        extra_prefix = extra_prefixes.get(canonical)
        if isinstance(extra_prefix, str):
            extra_prefix = extra_prefix.strip()
            if (
                extra_prefix
                and not extra_prefix.lstrip().startswith("-")
                and not prompt.lstrip().startswith(extra_prefix)
            ):
                prompt = extra_prefix + "\n\n" + prompt
    cfg = ((data.get("dispatch_prompts") or {}).get("complex_task_prefix") or {})
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return prompt
    if canonical is None:
        return prompt
    allowed_members = cfg.get("members") or ()
    if not isinstance(allowed_members, list) or canonical not in allowed_members:
        return prompt
    norm_kind = task_kind.strip().lower() if isinstance(task_kind, str) else ""
    allowed_kinds_raw = cfg.get("task_kinds") or ()
    if not isinstance(allowed_kinds_raw, list):
        return prompt
    allowed_kinds = {str(k).strip().lower() for k in allowed_kinds_raw}
    if norm_kind not in allowed_kinds:
        return prompt
    stripped = prompt.strip()
    exempt = {str(x).strip() for x in (cfg.get("exempt_prompts") or ()) if isinstance(x, str)}
    if stripped in exempt:
        return prompt
    rw_prefix = cfg.get("read_write_prefix")
    ro_prefix = cfg.get("read_only_prefix")
    if (not isinstance(rw_prefix, str) or not rw_prefix.strip() or rw_prefix.lstrip().startswith("-")
            or not isinstance(ro_prefix, str) or not ro_prefix.strip() or ro_prefix.lstrip().startswith("-")):
        raise ValueError("dispatch_prompts.complex_task_prefix 配置非法：前缀缺失或以 '-' 开头")
    effective_ro = (
        read_only
        if read_only is not None
        else (member in READ_ONLY_MEMBERS or norm_kind in READ_ONLY_KINDS)
    )
    desired_prefix = ro_prefix if effective_ro else rw_prefix
    mode = "read_only" if effective_ro else "read_write"
    for known in (rw_prefix, ro_prefix):
        if prompt.startswith(known):
            logger.info("standard_prompt member=%s task_kind=%s mode=%s action=normalized", member, norm_kind, mode)
            return desired_prefix + prompt[len(known):]
    marker = cfg.get("dedup_marker")
    if isinstance(marker, str) and marker and marker in prompt:
        logger.warning("standard_prompt member=%s task_kind=%s mode=%s action=marker_present_skipped", member, norm_kind, mode)
        return prompt
    logger.info("standard_prompt member=%s task_kind=%s mode=%s action=injected", member, norm_kind, mode)
    return desired_prefix + prompt


def _cli_specs(team: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    data = load_team() if team is None else team
    specs: dict[str, dict[str, Any]] = {}
    for ident, member in data["members"].items():
        cli_cfg = member.get("cli")
        if not isinstance(cli_cfg, dict):
            continue
        if ident == "deepseek":
            continue
        exe = expand_path(cli_cfg.get("default_path")) or cli_cfg["executable"]
        variants = cli_cfg.get("variants") or {}
        if "base_args" in cli_cfg:
            specs[ident] = {
                "member_id": ident,
                "executable": cli_cfg["executable"],
                "default_path": exe,
                "base_args": list(cli_cfg["base_args"]),
                "cli_cfg": cli_cfg,
            }
        for variant_name, variant_args in variants.items():
            specs[variant_name] = {
                "member_id": ident,
                "executable": cli_cfg["executable"],
                "default_path": exe,
                "base_args": list(variant_args),
                "cli_cfg": cli_cfg,
            }
    return specs


def _effective_timeout_sec(spec: dict[str, Any], timeout_sec: int | None) -> int | None:
    return timeout_sec


def _signal_process_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _run_command(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_sec: int | float | None,
    terminal: bool = False,
    terminal_label: str = "worker",
) -> subprocess.CompletedProcess:
    """Run a CLI command in its own process group and clean up the whole tree on timeout."""
    if terminal:
        return terminal_io.run_command(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            label=terminal_label,
        )
    if timeout_sec is None:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            _signal_process_group(proc, signal.SIGKILL)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                stdout, stderr = proc.communicate()
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        raise subprocess.TimeoutExpired(
            command,
            timeout_sec,
            output=stdout or "",
            stderr=stderr or "",
        ) from exc
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _deepseek_spec(team: dict[str, Any] | None = None) -> dict[str, Any]:
    data = load_team() if team is None else team
    cli_cfg = data["members"]["deepseek"]["cli"]
    return {
        **cli_cfg,
        "default_path": expand_path(cli_cfg.get("default_path")) or "/usr/local/bin/ds",
        "fallback_executable": cli_cfg.get("fallback_executable"),
        "fixed_model": cli_cfg.get("fixed_model", "deepseek-reasoner"),
        "default_effort": cli_cfg.get("default_effort", "high"),
        "effort_by_task_kind": cli_cfg.get("effort_by_task_kind", {}),
        "effort_levels": tuple(cli_cfg.get("effort_levels", ("off", "low", "high", "max"))),
    }


def _deepseek_channel_permission_mode(channel: str, team: dict[str, Any] | None = None) -> str:
    expected = _DEEPSEEK_CHANNEL_MODES.get(channel)
    if expected is None:
        raise ValueError(f"不支持的 DeepSeek 通道: {channel!r}")
    data = load_team() if team is None else team
    cli_cfg = ((data.get("members") or {}).get("deepseek") or {}).get("cli") or {}
    variants = cli_cfg.get("variants") or {}
    if isinstance(variants, dict) and channel in variants:
        args = variants[channel]
        if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
            raise ValueError(f"members.deepseek.cli.variants.{channel} 必须是字符串列表")
        if any(arg == "--add-dir" or arg.startswith("--add-dir=") for arg in args):
            raise ValueError("DeepSeek 通道不允许追加目录（--add-dir）")
        configured = None
        for index, arg in enumerate(args):
            if arg == "--permission-mode":
                if index + 1 >= len(args):
                    raise ValueError(f"members.deepseek.cli.variants.{channel} 缺少权限模式值")
                configured = args[index + 1]
            elif arg.startswith("--permission-mode="):
                configured = arg.split("=", 1)[1]
        if configured is not None and configured != expected:
            raise ValueError(f"DeepSeek 通道 {channel} 的权限模式配置必须为 {expected!r}")
    return expected


def _deepseek_write_task_kinds(team: dict[str, Any]) -> frozenset[str]:
    cli_cfg = ((team.get("members") or {}).get("deepseek") or {}).get("cli") or {}
    raw = cli_cfg.get("write_task_kinds")
    if raw is None:
        return _DEEPSEEK_WRITE_TASK_KINDS_FALLBACK
    if (
        not isinstance(raw, list)
        or not raw
        or any(not isinstance(kind, str) or not kind.strip() for kind in raw)
    ):
        raise ValueError("members.deepseek.cli.write_task_kinds 必须是非空字符串列表")
    kinds = frozenset(kind.strip() for kind in raw)
    groups = team.get("task_kinds") or {}
    code_kinds = {kind for kind in groups.get("code", ()) if isinstance(kind, str)}
    if not kinds <= code_kinds:
        raise ValueError("members.deepseek.cli.write_task_kinds 只能包含 code 组任务类型")
    return kinds


def subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    extra_paths = [
        os.path.expanduser("~/.local/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ]
    parts = [p for p in env.get("PATH", "").split(":") if p]
    for p in extra_paths:
        if p not in parts:
            parts.insert(0, p)
    env["PATH"] = ":".join(parts)
    return env


def resolve_bin(name: str, env_override: str | None = None, default_path: str | None = None) -> str | None:
    if env_override and os.environ.get(env_override):
        candidate = os.environ[env_override]
        if os.path.exists(candidate):
            return candidate
    expanded = expand_path(default_path)
    if expanded and os.path.isfile(expanded) and os.access(expanded, os.X_OK):
        return expanded
    return shutil.which(name, path=subprocess_env()["PATH"])


def _check_budget(effort):
    if isinstance(effort, str) and effort.strip().lower() in ("xhigh", "max"):
        raise ValueError("中台不支持 xhigh/max 授权验证，请由用户在主会话手动选择")


def _budget_begin(
    member: str,
    team: dict[str, Any],
    *,
    prompt: str,
    meta: dict[str, Any],
    task_kind: str | None = None,
    task_profile: str | None = None,
    source: str = "dispatch_cli",
    task_id: str | None = None,
    session_id: str | None = None,
    attempt_id: str | None = None,
) -> str:
    if attempt_id is not None:
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id 必须是非空字符串")
        return attempt_id
    return budget.begin_dispatch(
        member=member,
        worker=member,
        team=team,
        model=meta.get("model"),
        requested_effort=meta.get("effort_requested") or meta.get("effective_effort"),
        effective_effort=meta.get("effective_effort"),
        effort_clamped=meta.get("effort_clamped"),
        route_reason=meta.get("route_reason"),
        task_kind=task_kind,
        task_profile=task_profile,
        task_id=task_id,
        session_id=session_id,
        prompt_chars=len(prompt) if isinstance(prompt, str) else 0,
        source=source,
    )


def _budget_finish(
    attempt_id: str | None,
    *,
    outcome: str,
    output: str = "",
    duration_ms: float | None = None,
    usage: dict[str, Any] | None = None,
    error: str | None = None,
    cached: bool = False,
) -> None:
    if not attempt_id:
        return
    try:
        budget.finish_dispatch(
            attempt_id,
            outcome=outcome,
            output_chars=len(output) if isinstance(output, str) else 0,
            usage=usage,
            duration_ms=duration_ms,
            error=error,
            cached=cached,
        )
    except Exception as exc:
        logger.warning("budget finish failed attempt=%s err=%s", attempt_id, exc)


def _outcome_from_text(text: Any) -> str:
    if isinstance(text, str):
        stripped = text.lstrip()
        if stripped.startswith("[ERROR]"):
            return "error"
        if stripped.startswith("[STOPPED]"):
            return "stopped"
    return "ok"


def _adaptive_effort(
    team: dict[str, Any] | None,
    member: str,
    task_kind: str | None,
    *,
    model: str | None,
    effort: str | None,
    task_profile: str | None,
    difficulty: str | None,
    risk: str | None,
    long_context: bool,
    reasoning_insufficient: bool,
    same_hypothesis_failures: int,
) -> tuple[str, str] | None:
    """Return (effort, reason) only when acceptance history moves the preset by one step."""
    if any(value is not None for value in (model, effort, task_profile, difficulty, risk)):
        return None
    if long_context or reasoning_insufficient or same_hypothesis_failures:
        return None
    if not isinstance(task_kind, str) or not task_kind.strip():
        return None
    try:
        data = team if team is not None else load_team()
        record = router.recommend_route(data, member, task_kind)
    except (ValueError, KeyError, OSError):
        return None
    reason = record.get("reason") if isinstance(record, dict) else None
    if not isinstance(reason, str) or not (
        reason.startswith("escalated") or reason.startswith("downshifted")
    ):
        return None
    adaptive = record.get("effort")
    return (adaptive, reason) if isinstance(adaptive, str) and adaptive else None


def _route_reason(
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


def _worker_route(cfg, task_kind, model, options, *, explicit_effort=None, adaptive_effort=None):
    """Resolve worker model/effort from code-declared model capabilities.

    Returns (model, effort, clamp_info). Unsupported routes fail fast; depth is
    clamped only above the usable ceiling and the clamp is reported explicitly.
    """
    profile = options["task_profile"]
    if task_kind == TaskKind.DETERMINISTIC.value or profile == "local":
        raise ValueError("固定工作请使用本地脚本 local_script，不派模型")
    profiles = cfg.get("task_profiles", {})
    if profile is not None and (not isinstance(profile, str) or profile not in profiles):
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
    profile_explicit_no_effort = (
        profile is not None and defaults.get("model") is not None and defaults.get("effort") is None
    )
    task_effort = None if profile_explicit_no_effort else cfg.get("effort_by_task_kind", {}).get(task_kind)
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


def build_cli_command(
    member: str,
    prompt: str,
    executable: str,
    model: str | None = None,
    effort: str | None = None,
    *,
    task_kind: str | None = None,
    team: dict[str, Any] | None = None,
    _specs: dict[str, dict[str, Any]] | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    session: dict[str, Any] | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[list[str], dict[str, str]]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串，且不能仅包含空白字符")
    if prompt.lstrip().startswith("-"):
        raise ValueError("prompt 不能以 '-' 开头（忽略前导空白），以防注入 CLI 选项")

    specs = _specs if _specs is not None else _cli_specs(team)
    if member not in specs:
        raise ValueError(f"不支持的成员: {member}")
    spec = specs[member]
    cli_cfg = spec["cli_cfg"]
    options = spec.get("worker_options") or dict(
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )
    model_explicit = model is not None
    _check_budget(effort)
    worker_route = not spec.get("is_pm") and "task_profiles" in cli_cfg
    clamp_info = None
    adaptive = None
    if worker_route:
        adaptive = _adaptive_effort(
            team,
            member,
            task_kind,
            model=model,
            effort=effort,
            task_profile=options["task_profile"],
            difficulty=options["difficulty"],
            risk=options["risk"],
            long_context=options["long_context"],
            reasoning_insufficient=options["reasoning_insufficient"],
            same_hypothesis_failures=options["same_hypothesis_failures"],
        )
        model, worker_effort, clamp_info = _worker_route(
            cli_cfg, task_kind, model, options, explicit_effort=effort,
            adaptive_effort=adaptive[0] if adaptive else None,
        )
    elif any(v is not None for v in (task_profile, difficulty, risk)) or long_context or reasoning_insufficient or same_hypothesis_failures:
        raise ValueError("细分路由参数仅适用于非 PM 成员")
    is_dynamic_model = bool(cli_cfg.get("dynamic_model"))
    is_dynamic_effort = bool(cli_cfg.get("dynamic_effort", is_dynamic_model))

    if not is_dynamic_model and model is not None:
        raise ValueError(f"成员 {member} 的模型已固定，不允许动态指定 model")
    if not is_dynamic_effort and effort is not None:
        raise ValueError(f"成员 {member} 的思考等级已固定，不允许动态指定 effort")

    flags: list[str] = []
    always_emit = bool(cli_cfg.get("always_emit_defaults", False))

    if is_dynamic_model and "allowed_models" in cli_cfg:
        routed_model = cli_cfg["model_by_task_kind"].get(task_kind) if model is None else None
        selected = (routed_model or cli_cfg["default_model"]) if model is None else model
        if not isinstance(selected, str) or selected.strip() not in cli_cfg["allowed_models"]:
            raise ValueError(f"无效的模型: {selected!r}")
        model_meta = selected.strip()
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
            selected = norm_model or default_model
            flags.extend([cli_cfg.get("model_flag", "--model"), model_map.get(selected, selected) if cli_cfg.get("model_pass_actual", False) else selected])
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

    if is_dynamic_effort:
        effort_levels = tuple(cli_cfg.get("effort_levels") or ())
        norm_effort = None
        if effort is not None:
            if not isinstance(effort, str) or not (norm_effort := effort.strip().lower()) or norm_effort not in effort_levels:
                raise ValueError(f"无效的思考等级: {effort!r}")
        default_effort = cli_cfg.get("default_effort", "medium")
        routed = cli_cfg.get("effort_by_task_kind", {}).get(task_kind) if effort is None else None
        if worker_route and effort is None:
            routed = worker_effort
        selected = norm_effort or routed or default_effort
        _check_budget(selected)
        if selected not in cli_cfg.get("worker_effort_levels", effort_levels):
            raise ValueError(f"不支持的中台思考等级: {selected!r}")
        if spec["member_id"] == "antigravity":
            cap = get_model_capability(model_meta)
            if model_explicit:
                if norm_effort and norm_effort not in cap.supported_effort_levels:
                    raise ValueError("模型后缀与思考等级不匹配")
                if not norm_effort and selected not in cap.supported_effort_levels:
                    selected = cap.supported_effort_levels[0]
            elif selected not in cap.supported_effort_levels:
                matched = next(
                    (
                        candidate
                        for candidate in cli_cfg["allowed_models"]
                        if selected in get_model_capability(candidate).supported_effort_levels
                    ),
                    None,
                )
                if matched is None:
                    raise ValueError(f"模型与思考等级不匹配: {selected!r}")
                model_meta = matched
                flags[-1] = model_meta
            selected_model_id = model_meta
        elif model_meta == "gemini-flash":
            if norm_effort:
                raise ValueError("gemini-flash 不支持指定 thinking")
        if model_meta != "gemini-flash":
            if selected_model_id is not None:
                validate_model_capability(selected_model_id, effort=selected)
            if spec["member_id"] != "antigravity" and (norm_effort or routed or always_emit):
                flags.extend([cli_cfg.get("effort_flag", "--effort"), cli_cfg.get("effort_template", "{effort}").format(effort=selected)])
        source = options["task_profile"] or task_kind
        if routed and clamp_info:
            effort_meta = (
                f"{selected} (clamped:{clamp_info['requested']}->{clamp_info['effective']}; auto:{source})"
            )
        elif routed:
            effort_meta = f"{selected} (auto:{source})"
        else:
            effort_meta = norm_effort or f"default ({default_effort})"
        if model_meta == "gemini-flash":
            effort_meta = "unsupported"
        elif spec["member_id"] == "antigravity" and not routed:
            effort_meta = selected
    elif "fixed_effort" in cli_cfg:
        effort_meta = str(cli_cfg["fixed_effort"])
    else:
        effort_meta = "default"

    meta = {"model": model_meta, "effort": effort_meta}
    if is_dynamic_effort:
        meta["effective_effort"] = None if model_meta == "gemini-flash" else selected
    elif "fixed_effort" in cli_cfg:
        meta["effective_effort"] = str(cli_cfg["fixed_effort"])
    meta["route_reason"] = _route_reason(
        explicit_effort=effort if is_dynamic_effort else None,
        adaptive=adaptive if is_dynamic_effort else None,
        clamp_info=clamp_info if is_dynamic_effort else None,
        task_profile=options["task_profile"],
        difficulty=options["difficulty"],
        risk=options["risk"],
        model_explicit=model_explicit,
        non_reasoning=is_dynamic_effort and model_meta == "gemini-flash",
    )
    if meta["route_reason"].startswith("adaptive:"):
        logger.info(
            "effort adaptive member=%s task_kind=%s model=%s effort=%s reason=%s",
            member, task_kind, model_meta, meta.get("effective_effort"), meta["route_reason"],
        )
    if clamp_info and is_dynamic_effort:
        meta["effort_requested"] = clamp_info["requested"]
        meta["effort_clamped"] = f"{clamp_info['requested']}->{clamp_info['effective']}"
        logger.info(
            "effort clamped member=%s model=%s requested=%s effective=%s allowed=%s",
            member, model_meta, clamp_info["requested"], clamp_info["effective"],
            cli_cfg.get("worker_effort_levels", cli_cfg.get("effort_levels")),
        )

    for name, values in (("add_dirs", add_dirs), ("allowed_tools", allowed_tools)):
        if values is not None and (isinstance(values, (str, bytes)) or not isinstance(values, Sequence)):
            raise ValueError(f"{name} 必须是序列")
    if (add_dirs or allowed_tools) and spec["member_id"] != "claude":
        raise ValueError(f"成员 {member} 不支持 add_dirs 或 allowed_tools")

    def validate(value: str, name: str) -> str:
        if not value.strip() or value.lstrip().startswith("-") or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
            raise ValueError(f"{name} 包含无效值: {value!r}")
        return value

    for directory in add_dirs or ():
        if not isinstance(directory, (str, Path)):
            raise ValueError("add_dirs 必须包含字符串或 Path")
        raw = validate(str(directory), "add_dirs")
        expanded = validate(str(expand_path(raw)), "add_dirs")
        flags.extend(["--add-dir", expanded])
    if allowed_tools:
        if any(arg == "--allowedTools" or arg.startswith("--allowedTools=") for arg in spec["base_args"]):
            raise ValueError("base_args 已包含 --allowedTools")
        tools = []
        for tool in allowed_tools:
            if not isinstance(tool, str):
                raise ValueError("allowed_tools 必须包含字符串")
            tools.append(validate(tool, "allowed_tools"))
        flags.extend(["--allowedTools", ",".join(tools)])

    base_args = list(spec["base_args"])
    session_flags: list[str] = []
    protocol = session.get("protocol") if isinstance(session, dict) else None
    if protocol is not None:
        if protocol not in sessions.SUPPORTED_PROTOCOLS:
            raise ValueError(f"不支持的会话绑定协议: {protocol!r}")
        if protocol == "codex":
            output_file = session.get("output_file")
            if (
                not isinstance(output_file, str)
                or not output_file.strip()
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in output_file)
            ):
                raise ValueError("codex 会话绑定缺少合法 output_file")
            resume_id = session.get("resume_session_id")
            if resume_id is not None:
                sessions.validate_session_id(resume_id, "resume_session_id")
                removed_sandbox = None
                if "--sandbox" in base_args:
                    idx = base_args.index("--sandbox")
                    if idx + 1 < len(base_args):
                        removed_sandbox = base_args[idx + 1]
                        base_args = base_args[:idx] + base_args[idx + 2:]
                    else:
                        base_args = base_args[:idx]
                if base_args and base_args[0] == "exec":
                    base_args = ["exec", "resume"] + base_args[1:]
                else:
                    base_args = ["exec", "resume"] + base_args
                if removed_sandbox:
                    flags.extend(["-c", f'sandbox_mode="{removed_sandbox}"'])
                session_flags = ["--json", "-o", output_file, resume_id]
            else:
                session_flags = ["--json", "-o", output_file]
        elif protocol == "claude":
            resume_id = session.get("resume_session_id")
            if resume_id is not None:
                sessions.validate_session_id(resume_id, "resume_session_id")
                session_flags = ["--resume", resume_id, "--output-format", "json"]
            else:
                new_id = session.get("new_session_id")
                if new_id is None:
                    raise ValueError("claude 会话绑定缺少 new_session_id")
                sessions.validate_session_id(new_id, "new_session_id")
                session_flags = ["--session-id", new_id, "--output-format", "json"]
        elif protocol == "pi":
            resume_id = session.get("resume_session_id")
            session_id = resume_id if resume_id is not None else session.get("new_session_id")
            if session_id is None:
                raise ValueError("pi 会话绑定缺少 new_session_id")
            sessions.validate_session_id(
                session_id,
                "resume_session_id" if resume_id is not None else "new_session_id",
            )
            resume_file = session.get("resume_file")
            # --session-id will create an empty session when the ID is missing.
            session_flags = ["--mode", "json", "--print"]
            session_flags.extend(["--session", resume_file] if resume_file else ["--session-id", session_id])
        elif protocol == "agy":
            resume_id = session.get("resume_session_id")
            session_flags = ["--output-format", "json"]
            if resume_id is not None:
                sessions.validate_session_id(resume_id, "resume_session_id")
                session_flags.extend(["--conversation", resume_id])
    if protocol == "agy" or spec["member_id"] == "antigravity":
        # agy --print takes the prompt as its value; keep flags after it.
        args = [executable] + list(base_args)
        if "--print" in args:
            index = args.index("--print") + 1
            return args[:index] + [prompt] + args[index:] + flags + session_flags, meta
        return args + flags + session_flags + [prompt], meta
    command = [executable] + base_args + flags + session_flags
    if any(arg == option or arg.startswith(option + "=") for arg in command[1:] for option in ("--allowedTools", "--add-dir")):
        command.append("--")
    return command + [prompt], meta


def build_deepseek_command(
    executable: str,
    effort: str | None = None,
    *,
    task_kind: str | None = None,
    patch_dir: Path | None = None,
    team: dict[str, Any] | None = None,
    permission_mode: str = "read-only",
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[list[str], dict[str, str]]:
    if permission_mode not in ("read-only", "workspace-write"):
        raise ValueError(f"不支持的 DeepSeek 权限模式: {permission_mode!r}")
    data_team = team if team is not None else load_team()
    spec = _deepseek_spec(data_team)
    _check_budget(effort)
    allowed = spec.get("worker_effort_levels", spec["effort_levels"])
    fixed_model = str(spec["fixed_model"])
    validate_model_capability(fixed_model, task_kind=task_kind)
    adaptive = _adaptive_effort(
        data_team,
        "deepseek",
        task_kind,
        model=None,
        effort=effort,
        task_profile=task_profile,
        difficulty=difficulty,
        risk=risk,
        long_context=long_context,
        reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )
    _, routed, clamp_info = _worker_route(spec, task_kind, None, dict(
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    ), explicit_effort=effort, adaptive_effort=adaptive[0] if adaptive else None)
    if effort is not None:
        routed = None
        clamp_info = None
    if effort is None:
        norm_effort = routed or spec["default_effort"]
    elif not isinstance(effort, str) or (norm_effort := effort.strip().lower()) not in allowed:
        raise ValueError(f"不支持的 DeepSeek 思考档: {effort!r}，允许值: {list(allowed)}")
    _check_budget(norm_effort)
    validate_model_capability(fixed_model, effort=norm_effort)
    if patch_dir is not None and Path(patch_dir).resolve() != DEEPSEEK_PATCH_DIR.resolve():
        raise ValueError("DeepSeek 仅允许项目内的思考档补丁文件")
    base_patch_dir = DEEPSEEK_PATCH_DIR
    patch_path = base_patch_dir / f"{norm_effort}.yml"
    if not patch_path.is_file():
        raise ValueError(f"缺少 DeepSeek 思考档补丁文件: {patch_path}")
    use_ds = Path(executable).name == "ds"
    if routed and clamp_info:
        effort_meta = (
            f"{norm_effort} (clamped:{clamp_info['requested']}->{clamp_info['effective']}; "
            f"auto:{task_profile or task_kind})"
        )
    elif routed:
        effort_meta = f"{norm_effort} (auto:{task_profile or task_kind})"
    else:
        effort_meta = norm_effort
    meta = {
        "model": fixed_model,
        "effort": effort_meta,
        "permission_mode": permission_mode,
        "effective_effort": norm_effort,
        "route_reason": _route_reason(
            explicit_effort=effort,
            adaptive=adaptive,
            clamp_info=clamp_info,
            task_profile=task_profile,
            difficulty=difficulty,
            risk=risk,
            model_explicit=False,
            non_reasoning=False,
        ),
    }
    if meta["route_reason"].startswith("adaptive:"):
        logger.info(
            "effort adaptive member=deepseek task_kind=%s model=%s effort=%s reason=%s",
            task_kind, fixed_model, norm_effort, meta["route_reason"],
        )
    if clamp_info:
        meta["effort_requested"] = clamp_info["requested"]
        meta["effort_clamped"] = f"{clamp_info['requested']}->{clamp_info['effective']}"
        logger.info(
            "effort clamped member=deepseek model=%s requested=%s effective=%s allowed=%s",
            fixed_model, clamp_info["requested"], clamp_info["effective"], list(allowed),
        )
    return (
        [
            executable,
            *(["deepseek"] if use_ds else []),
            "--profile",
            "headless",
            "--patch",
            str(patch_path),
            "--permission-mode",
            permission_mode,
            "--json",
            "-",
        ],
        meta,
    )


def _resolve_channel_fallback_reason(
    task_kind: str,
    fallback_reason: str | None,
    channel_fallback_reason: str | None,
) -> str | None:
    if fallback_reason == "auth_or_captcha" or channel_fallback_reason == "auth_or_captcha":
        return "auth_or_captcha"
    if channel_fallback_reason is not None:
        return channel_fallback_reason
    if task_kind in get_kinds("web_first"):
        return fallback_reason
    return None


def enforce_dispatch_gates(
    member: str,
    *,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    team: dict[str, Any] | None = None,
    allow_self_cli: bool = False,
    entry: str | None = None,
) -> None:
    """Enforce role and Web-first dispatch gates before spawning a subprocess."""
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("派单必须显式指定 task_kind")
    data = load_team() if team is None else team
    canonical = resolve_member_id(member, data)
    if entry is None:
        active = sessions.get_active_main()
        entry = active[0] if active else ""
    active_pm = resolve_active_pm(data, main_cli=entry)
    if canonical == active_pm == "xiaolongbao":
        raise ValueError("PM self-CLI dispatch is blocked; execute in current session")
    if canonical == active_pm and (not nonempty(fallback_reason) or not evidence(fallback_evidence)):
        raise ValueError("PM author requires a nonempty fallback reason and evidence file")
    if (
        canonical == active_pm
        and (data.get("policies") or {}).get("block_pm_self_cli_dispatch") is True
        and not allow_self_cli
    ):
        raise ValueError(
            "PM self-CLI dispatch is blocked to avoid double quota consumption; "
            "execute in current session or pass allow_self_cli=True"
        )
    if member in WRITE_MEMBERS and task_kind != TaskKind.RESEARCH.value and reviewer is None:
        raise ValueError("写入类派单必须指定跨家族 reviewer")
    if reviewer is not None:
        _check_role(
            entry=entry, pm=active_pm,
            author=canonical,
            reviewer=reviewer,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            team=data,
        )
    check_dispatch(
        task_kind=task_kind,
        channel="local_cli",
        platform=platform,
        fallback_reason=_resolve_channel_fallback_reason(task_kind, fallback_reason, channel_fallback_reason),
        chatgpt_web_evidence=chatgpt_web_evidence,
    )


def probe_team(team: dict[str, Any] | None = None) -> dict[str, Any]:
    data = load_team() if team is None else team
    binaries: dict[str, str | None] = {}
    for ident, member in data["members"].items():
        cli_cfg = member.get("cli")
        if not isinstance(cli_cfg, dict):
            continue
        exe_name = cli_cfg["executable"]
        binaries[exe_name] = resolve_bin(exe_name, default_path=cli_cfg.get("default_path"))
    binaries["adb"] = resolve_bin("adb")
    binaries["ego-browser"] = resolve_bin("ego-browser")
    fallback = _deepseek_spec(data)["fallback_executable"]
    if fallback:
        binaries[fallback] = resolve_bin(fallback)
    deepseek_bin = binaries.get("ds") or binaries.get("deepseek")
    return {
        "binaries": binaries,
        "deepseek": {"ok": deepseek_bin is not None, "executable": deepseek_bin},
        "default_cwd": DEFAULT_CWD,
    }


def _codex_progress(stderr: str, prompt: str) -> str:
    if not stderr.strip():
        return "stderr 为空"
    # Keep only known CLI markers. Free-form logs can contain the review material.
    before, marker, after = stderr.partition("\nuser\n")
    lines = before.splitlines()
    if marker and after.startswith(prompt + "\n"):
        lines.append("user")
        lines.extend(after[len(prompt) + 1:].splitlines())
    milestones = []
    for line in lines:
        if line.startswith("OpenAI Codex v"):
            label = "CLI 已启动"
        elif line == "user":
            label = "CLI 已回显提示词"
        elif re.fullmatch(r"hook: (SessionStart|UserPromptSubmit|Stop)( Completed)?", line):
            label = line
        elif retry := re.match(r"Reconnecting\.{3}\s*\d+/\d+", line):
            label = retry[0]
        elif "codex_mcp::rmcp_client:" in line and "MCP server startup failed" in line:
            label = "Codex 内部 MCP 服务启动失败"
        elif line == "codex":
            label = "已出现模型回复标记"
        else:
            continue
        milestones.append(label)
    return " → ".join(milestones[-4:]) or "stderr 有输出，未识别到阶段标记"


def _transport_summary(stderr: str) -> str:
    # Reconstruct records from typed fields; never return a raw debug line.
    from urllib.parse import urlsplit

    safe_paths = {"backend-api", "wham", "codex", "models", "responses", "ps", "mcp",
                  "routing", "route", "routes", "discovery", "workspace", "workspaces",
                  "analytics-events", "events", "plugins", "installed",
                  "accounts", "check", "v1", "v2", "api", "auth", "token", "oauth"}
    records = []
    for line in stderr.splitlines():
        fields = []
        for raw in re.findall(r"""(?:https?|wss?)://[^\s"'<>),]+""", line):
            try:
                url = urlsplit(raw)
                host = url.hostname or ""
                if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
                    continue
                path = "/".join(s if s in safe_paths else "*" for s in url.path.split("/") if s)
                authority = f"{host}:{url.port}" if url.port else host
                fields.append(f"{url.scheme}://{authority}/{path}")
            except ValueError:
                continue
        fields.extend("HTTP " + n for n in re.findall(
            r"(?i)(?:HTTP/[0-9.]+\s+|(?:status(?:_code| code)?)[=: ]+)([1-5]\d\d)\b", line))
        fields.extend(re.findall(r"(?i)os error -?\d+|connection refused|connection reset|"
                                 r"operation not permitted|permission denied|unknownissuer|"
                                 r"dns error|request timed out|connection timed out|"
                                 r"workspace routing discovery failed", line))
        record = " | ".join(dict.fromkeys(fields))
        if record and record not in records:
            records.append(record)
    if "ERROR: workspace routing discovery failed" in stderr.splitlines():
        records.append("ERROR: workspace routing discovery failed")
    return "\n".join(records[-32:]) or "未捕获可识别的 transport 字段"


def _validate_deepseek_channel(
    member: str,
    prompt: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    allow_self_cli: bool = False,
    entry: str,
    team: dict[str, Any],
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[list[str], dict[str, str]]:
    if member not in DEEPSEEK_CHANNELS:
        raise ValueError(f"不支持的 DeepSeek 通道: {member!r}")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串，且不能仅包含空白字符")
    if prompt.lstrip().startswith("-"):
        raise ValueError("prompt 不能以 '-' 开头（忽略前导空白），以防注入 CLI 选项")
    if resolve_member_id(member, team) != "deepseek":
        raise ValueError(f"DeepSeek 通道必须映射到真实成员 deepseek: {member!r}")
    if model is not None:
        raise ValueError(f"成员 {member} 的模型已固定，不允许动态指定 model")
    mode = _deepseek_channel_permission_mode(member, team)
    if add_dirs is not None:
        if isinstance(add_dirs, (str, bytes)) or not isinstance(add_dirs, Sequence):
            raise ValueError("add_dirs 必须是序列")
        if len(add_dirs) > 0:
            raise ValueError(f"成员 {member} 不支持追加目录（add_dirs）")
    if allowed_tools is not None:
        if isinstance(allowed_tools, (str, bytes)) or not isinstance(allowed_tools, Sequence):
            raise ValueError("allowed_tools 必须是序列")
        if len(allowed_tools) > 0:
            raise ValueError(f"成员 {member} 不支持 add_dirs 或 allowed_tools")
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("派单必须显式指定 task_kind")
    if mode == "workspace-write":
        allowed_kinds = _deepseek_write_task_kinds(team)
        if task_kind not in allowed_kinds:
            raise ValueError(
                f"{member} 仅允许明确实施任务 {sorted(allowed_kinds)} 使用 workspace-write，"
                f"拒绝 {task_kind!r}"
            )
    cli_cfg = ((team.get("members") or {}).get("deepseek") or {}).get("cli") or {}
    command, meta = build_deepseek_command(
        cli_cfg.get("executable", "ds"),
        effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        task_kind=task_kind,
        team=team,
        permission_mode=mode,
    )
    validate_prompt_budget(meta["model"], prompt)
    enforce_dispatch_gates(
        member,
        reviewer=reviewer,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        team=team,
        entry=entry,
        allow_self_cli=allow_self_cli,
    )
    return command, meta


def validate_cli_dispatch(
    member: str,
    prompt: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    allow_self_cli: bool = False,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    _entry: str | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    fresh_session: bool = False,
    task_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[str], dict[str, str]]:
    _validate_context_files(context_files)
    if not isinstance(fresh_session, bool):
        raise ValueError("fresh_session 必须为布尔值")
    sessions.normalize_task_id(task_id)
    identity = sessions.normalize_main_identity(main_cli, main_session_id)
    if _entry is None:
        identity = identity or sessions.get_active_main()
    entry = identity[0] if identity else (_entry or "")
    team = load_team()
    if member in DEEPSEEK_CHANNELS:
        command, meta = _validate_deepseek_channel(
            member,
            prompt,
            model=model,
            effort=effort,
            reviewer=reviewer,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            allow_self_cli=allow_self_cli,
            entry=entry,
            team=team,
        )
        deepseek_cli = team["members"]["deepseek"]["cli"]
        specs = {
            member: {
                "member_id": "deepseek",
                "executable": deepseek_cli["executable"],
                "default_path": expand_path(deepseek_cli.get("default_path")) or deepseek_cli["executable"],
                "base_args": [],
                "cli_cfg": deepseek_cli,
            }
        }
        return team, specs, command, meta
    specs = _cli_specs(team)
    if member not in specs:
        raise ValueError(f"不支持的成员: {member}")
    if specs[member]["member_id"] == resolve_active_pm(team, main_cli=entry):
        # An authorized PM fallback is not a worker assignment, including on resume.
        cfg = dict(specs[member]["cli_cfg"], model_by_task_kind={}, effort_by_task_kind={})
        specs[member] = dict(specs[member], cli_cfg=cfg, is_pm=True)
    else:
        # Native resume rebuilds the command using these same per-request specs.
        specs[member]["worker_options"] = dict(
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
        )
    command, meta = build_cli_command(
        member,
        prompt,
        specs[member]["executable"],
        model,
        effort,
        task_kind=task_kind,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        team=team,
        _specs=specs,
        add_dirs=add_dirs,
        allowed_tools=allowed_tools,
    )
    enforce_dispatch_gates(
        member,
        reviewer=reviewer,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        team=team,
        entry=entry,
        allow_self_cli=allow_self_cli,
    )
    if specs[member]["member_id"] == "xiaolongbao" and sessions.normalize_task_id(task_id) is None:
        raise ValueError(
            "小笼包派单必须传 task_id（同一任务续调用同一 task_id；新任务换新 task_id，默认新建会话）"
        )
    return team, specs, command, meta


def _strict_resume_error(session_id: str, reason: str) -> str:
    return f"任务会话 {session_id} 续接失败：{reason}；如需另起，请传 fresh_session=True"


def _pi_recovery_code(error: str | None) -> str | None:
    if not error:
        return None
    code = error.strip().removeprefix("Native response failed verification: ")
    if code.startswith("[") and code.endswith("]"):
        code = code[1:-1]
    return code if code in _PI_RECOVERABLE_ERRORS else None


def _pi_recovery_prompt(code: str) -> str:
    if code in _PI_UNSUPPORTED_NATIVE_TOOL_ERRORS:
        return _PI_NATIVE_TOOL_CONTINUE_PROMPT
    return _PI_CONTINUE_PROMPT


def _dispatch_bound_cli(
    *,
    member: str,
    spec: dict[str, Any],
    specs: dict[str, dict[str, Any]],
    team: dict[str, Any],
    meta: dict[str, str],
    effective_prompt: str,
    executable: str,
    cwd: str,
    timeout_sec: int | None,
    model: str | None,
    effort: str | None,
    task_kind: str | None,
    transport_debug: bool,
    add_dirs: Sequence[str | Path] | None,
    allowed_tools: Sequence[str] | None,
    env: dict[str, str],
    effective_max_chars: int,
    log_dir: Path | None,
    main_identity: tuple[str, str] | None,
    protocol: str,
    terminal: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    allow_cache: bool = False,
    task_profile: str | None = None,
) -> tuple[str, bool, dict[str, Any] | None]:
    normalized_task_id = sessions.normalize_task_id(task_id)
    if not isinstance(fresh_session, bool):
        raise ValueError("fresh_session 必须为布尔值")
    key, scope = sessions.binding_scope(main_identity, member, spec, cwd) if main_identity else (None, {})
    mode = sessions.worker_mode(member, spec)
    worker_member = spec.get("member_id") or member
    try:
        with ExitStack() as locks:
            locks.enter_context(sessions.task_dispatch_lock(normalized_task_id, member))
            if key is not None:
                locks.enter_context(sessions.session_lock(key))
            task_record = None
            if normalized_task_id is not None and not fresh_session:
                task_record = sessions.select_task_session(
                    normalized_task_id, worker=member, worker_member=worker_member, protocol=protocol,
                    mode=mode, cwd=cwd, model=meta.get("model"), effort=meta.get("effective_effort"),
                )
            record = sessions.get_binding(key) if key is not None else None
            resume_id = record.get("session_id") if record and record.get("status") != "invalid" else None
            rebuilt_reason = "fresh_session" if fresh_session else None
            context_tokens = 0
            resume_file = None
            if task_record is not None:
                resume_id = task_record["session_id"]
                locks.enter_context(sessions.dispatch_session_lock(
                    protocol, resume_id, task_id=normalized_task_id, member=member,
                ))
                if protocol == "pi":
                    resume_file = _pi_resume_file(resume_id, task_record, cwd)
                elif protocol == "agy":
                    resume_file = _agy_resume_file(resume_id)
            elif fresh_session:
                resume_id = None
            elif record and sessions.is_valid_session_id(resume_id):
                bound_task = record.get("last_task_id")
                if normalized_task_id != bound_task and (normalized_task_id is not None or record.get("task_indexed")):
                    rebuilt_reason = f"task_id_changed:{bound_task or 'unset'}->{normalized_task_id or 'unset'}"
                    resume_id = None
                else:
                    context_tokens = record.get("context_tokens") or 0
                    if protocol != "pi" and record.get("context_tokens") is None:
                        context_tokens = sessions.estimate_context_tokens(record.get("last_usage"))
            current_resume = resume_id if sessions.is_valid_session_id(resume_id) else None
            if current_resume is not None and task_record is None:
                locks.enter_context(sessions.dispatch_session_lock(
                    protocol, current_resume, task_id=normalized_task_id, member=member,
                ))
            recover_pi = worker_member == "xiaolongbao" and protocol == "pi"
            recovery_code = None
            failed_pi_usage = None

            def persist(
                session_id: str, *, status: str = "completed",
                parsed: dict[str, Any] | None = None, error: str | None = None,
            ) -> None:
                parsed = parsed or {}
                usage = parsed.get("usage")
                measured_context = parsed.get("context_tokens")
                if protocol != "pi":
                    measured_context = sessions.explicit_context_tokens(usage)
                if normalized_task_id is not None:
                    path = resume_file if session_id == current_resume else None
                    if protocol in ("pi", "agy") and path is None:
                        path = _find_task_session_file(protocol, session_id)
                    note = rebuilt_reason
                    if task_record is not None:
                        adopted = main_identity and task_record.get("owner_main") != {
                            "main_cli": main_identity[0], "main_session_id": main_identity[1],
                        }
                        note = "adopted" if adopted and status == "completed" else "resumed"
                    if recovery_code:
                        note = f"{note}; auto_resume:{recovery_code}" if note else f"auto_resume:{recovery_code}"
                    sessions.record_task_session(
                        normalized_task_id, member=member, worker_member=worker_member,
                        protocol=protocol, mode=mode, cwd=cwd, session_id=session_id,
                        model=meta.get("model"), effort=meta.get("effective_effort"), status=status,
                        session_file=str(path) if path else None, prompt_chars=len(effective_prompt),
                        owner_main=main_identity if status == "completed" else None,
                        context_tokens=measured_context, error=error, note=note, usage=usage,
                    )
                if key is None:
                    return
                if status == "completed":
                    sessions.update_success(
                        key, scope, session_id, usage=usage, rebuilt_reason=rebuilt_reason,
                        task_id=normalized_task_id, clear_task_id=normalized_task_id is None,
                        context_tokens=measured_context, task_indexed=normalized_task_id is not None,
                    )
                elif task_record is None:
                    sessions.remember_session(
                        key, scope, session_id, error=error, rebuilt_reason=rebuilt_reason,
                        task_id=normalized_task_id, clear_task_id=normalized_task_id is None,
                        task_indexed=normalized_task_id is not None,
                    )

            def failed_resume(reason: str, parsed: dict[str, Any] | None = None):
                persist(current_resume, status="error", parsed=parsed if recover_pi else None, error=reason)
                return f"[ERROR] {_strict_resume_error(current_resume, reason)}", False, (parsed or {}).get("usage")

            cache_key = None
            use_cache = allow_cache and not task_record and not (normalized_task_id and fresh_session)
            if use_cache and cache.cacheable_task_kind(task_kind) and cache.enabled(team):
                try:
                    from .cli import workspace_fingerprint
                    session_state = (
                        "fresh" if current_resume is None
                        else (
                            f"{current_resume}:"
                            f"{int(record.get('turns') or 0) if isinstance(record, dict) else 0}:"
                            f"{context_tokens}"
                        )
                    )
                    cache_key = cache.make_key(
                        member=member,
                        model=meta.get("model"),
                        effort=meta.get("effective_effort"),
                        task_kind=task_kind,
                        task_profile=task_profile,
                        prompt=effective_prompt,
                        cwd=str(Path(cwd).resolve()) if isinstance(cwd, (str, Path)) else str(cwd),
                        workspace_fingerprint=workspace_fingerprint(),
                        task_id=normalized_task_id,
                        session_state=session_state,
                    )
                    hit = cache.lookup(cache_key, team)
                except Exception as exc:
                    logger.warning("dispatch_cli bound cache lookup skipped member=%s err=%s", member, exc)
                    cache_key, hit = None, None
                if hit is not None:
                    logger.info("dispatch_cli cache hit member=%s task_kind=%s bound=true", member, task_kind)
                    return hit["text"], True, None
            deadline = time.monotonic() + timeout_sec if recover_pi and timeout_sec is not None else None
            for attempt in range(2):
                fresh_id = str(uuid.uuid4()) if protocol in ("claude", "pi") and not current_resume else None
                with tempfile.TemporaryDirectory(prefix="cowork-session-") as tmpdir:
                    output_file = str(Path(tmpdir) / "output.txt") if protocol == "codex" else None
                    session_spec = {
                        "protocol": protocol,
                        "resume_session_id": current_resume,
                        "resume_file": str(resume_file) if resume_file else None,
                        "new_session_id": fresh_id,
                        "output_file": output_file,
                    }
                    command, _ = build_cli_command(
                        member,
                        _pi_recovery_prompt(recovery_code) if recovery_code else effective_prompt,
                        executable,
                        model,
                        effort,
                        task_kind=task_kind,
                        team=team,
                        _specs=specs,
                        add_dirs=add_dirs,
                        allowed_tools=allowed_tools,
                        session=session_spec,
                    )
                    logger.info(
                        "dispatch_cli member=%s model=%s effort=%s cwd=%s session_key=%s protocol=%s resume=%s",
                        member,
                        meta["model"],
                        meta["effort"],
                        cwd,
                        key,
                        protocol,
                        bool(current_resume),
                    )
                    try:
                        run_timeout = timeout_sec
                        if recovery_code and deadline is not None:
                            run_timeout = deadline - time.monotonic()
                            if run_timeout <= 0:
                                raise subprocess.TimeoutExpired(command, timeout_sec)
                        res = _run_command(
                            command,
                            cwd=cwd,
                            env=env,
                            timeout_sec=run_timeout,
                            terminal=terminal,
                            terminal_label=member,
                        )
                    except subprocess.TimeoutExpired as exc:
                        reason = f"执行超时（>{timeout_sec}s）"
                        partial = (
                            sessions.parse_pi_output(exc.stdout)
                            if protocol == "pi" and isinstance(exc.stdout, str) else {}
                        )
                        if failed_pi_usage:
                            partial["usage"] = sessions.pi_usage([
                                {"usage": failed_pi_usage}, {"usage": partial.get("usage")},
                            ])
                        if task_record is not None:
                            return failed_resume(reason, partial)
                        session_hint = current_resume or fresh_id
                        if sessions.is_valid_session_id(session_hint):
                            persist(session_hint, status="timeout", parsed=partial, error=f"timeout>{timeout_sec}s")
                            reason += f"\n[session_id: {session_hint}]"
                        return f"[ERROR] {member} {reason}", False, partial.get("usage")
                    except Exception as exc:
                        if task_record is not None or recovery_code:
                            return failed_resume(f"启动 {member} 失败: {exc!r}", {"usage": failed_pi_usage})
                        return f"[ERROR] 启动 {member} 失败: {exc!r}", False, None
                    if protocol == "pi":
                        parsed = sessions.parse_pi_output(res.stdout)
                        pi_error = parsed.get("error")
                        if recover_pi and not pi_error and res.returncode > 0 and _pi_recovery_code(res.stderr):
                            pi_error = res.stderr.strip()
                        code = _pi_recovery_code(pi_error)
                        expected_sid = current_resume or fresh_id
                        parsed_sid = parsed.get("session_id")
                        if recover_pi and code and attempt == 0 and res.returncode >= 0 and (
                            parsed_sid in (None, expected_sid) and (deadline is None or time.monotonic() < deadline)
                        ):
                            try:
                                if current_resume is None:
                                    locks.enter_context(sessions.dispatch_session_lock(
                                        protocol, expected_sid, task_id=normalized_task_id, member=member,
                                    ))
                                path = _pi_resume_file(expected_sid, task_record or {}, cwd)
                                last_user = next((
                                    message for message in reversed(_pi_session_messages(path))
                                    if message.get("role") == "user"
                                ), {})
                                if not _prompt_matches(_pi_message_text(last_user), _squash_text(effective_prompt)):
                                    raise ValueError("Pi 会话未记录当前派单提示")
                            except (ValueError, OSError) as exc:
                                logger.warning("Pi recovery skipped task_id=%s code=%s reason=%s", normalized_task_id, code, exc)
                            else:
                                current_resume, resume_file = expected_sid, path
                                recovery_code, failed_pi_usage = code, parsed.get("usage")
                                cache_key = None
                                logger.info("Pi auto resume task_id=%s session=%s code=%s", normalized_task_id, current_resume, code)
                                continue
                        if failed_pi_usage:
                            parsed["usage"] = sessions.pi_usage([
                                {"usage": failed_pi_usage}, {"usage": parsed.get("usage")},
                            ])
                        if recovery_code and res.returncode == 0 and not pi_error and not parsed_sid:
                            return failed_resume("worker 未返回可核验的 session_id", parsed)
                        if recovery_code and parsed_sid not in (None, expected_sid):
                            return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                        if recover_pi and pi_error:
                            if current_resume is not None and parsed_sid not in (None, current_resume):
                                return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                            persist(expected_sid, status="error", parsed=parsed, error=pi_error)
                            reason = _strict_resume_error(expected_sid, pi_error) if current_resume else pi_error
                            return f"[ERROR] {member} {reason}\n[session_id: {expected_sid}]", False, parsed.get("usage")
                    if res.returncode == 0:
                        if protocol == "codex":
                            parsed = sessions.parse_codex_output(res.stdout, output_file)
                        elif protocol == "claude":
                            parsed = sessions.parse_claude_output(res.stdout)
                        elif protocol == "agy":
                            parsed = sessions.parse_agy_output(res.stdout)
                        parsed_sid = parsed.get("session_id")
                        if task_record is not None:
                            if parsed_sid and parsed_sid != current_resume:
                                return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                            if parsed.get("error"):
                                return failed_resume(parsed["error"], parsed)
                            if not parsed_sid:
                                return failed_resume("worker 未返回可核验的 session_id", parsed)
                        if parsed.get("error"):
                            return f"[ERROR] {member} {parsed['error']}", False, parsed.get("usage")
                        session_id = parsed_sid or current_resume or fresh_id
                        if sessions.is_valid_session_id(session_id):
                            persist(session_id, parsed=parsed)
                        elif normalized_task_id is not None:
                            return f"[ERROR] {member} 未返回会话 ID，无法登记任务会话", False, parsed.get("usage")
                        cache_text = str(parsed.get("text") or "").strip() or "(执行完成，无标准输出)"
                        out = cache_text
                        if protocol in ("pi", "agy") and sessions.is_valid_session_id(session_id):
                            out = f"{out}\n\n[session_id: {session_id}]"
                        if cache_key is not None:
                            try:
                                cache.store(
                                    cache_key,
                                    text=cache_text,
                                    member=member,
                                    model=meta.get("model"),
                                    effort=meta.get("effective_effort"),
                                    task_kind=task_kind,
                                    task_profile=task_profile,
                                    team=team,
                                )
                            except Exception as exc:
                                logger.warning("dispatch_cli bound cache store failed member=%s err=%s", member, exc)
                        return (
                            _spill_long_output(out, label=member, max_chars=effective_max_chars, log_dir=log_dir),
                            False, parsed.get("usage"),
                        )
                    if task_record is not None or recovery_code:
                        reason = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:300]
                        return failed_resume(f"exit={res.returncode} {reason}".strip(), parsed if recovery_code else None)
                    if (
                        current_resume
                        and attempt == 0
                        and sessions.is_resume_failure(res.returncode, res.stdout, res.stderr)
                    ):
                        reason = (
                            ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:300]
                            or f"exit={res.returncode}"
                        )
                        if key is not None:
                            sessions.mark_invalid(key, reason, rebuilt_reason=rebuilt_reason)
                        logger.warning(
                            "dispatch_cli session resume failed; rebuilding key=%s member=%s reason=%s",
                            key,
                            member,
                            reason,
                        )
                        current_resume = None
                        rebuilt_reason = "resume_failed: " + reason
                        continue
                    failed_session_id = current_resume or fresh_id
                    if protocol in ("pi", "claude") and sessions.is_valid_session_id(failed_session_id):
                        persist(failed_session_id, status="error", error=f"exit={res.returncode}")
                    if transport_debug:
                        err_out = (
                            f"[ERROR] {member} exit={res.returncode}\n"
                            + _transport_summary(res.stderr)
                        )
                    else:
                        err_out = (
                            f"[ERROR] {member} exit={res.returncode}\n"
                            f"--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}"
                        )
                    return (
                        _spill_long_output(
                            err_out,
                            label=f"{member}-err",
                            max_chars=effective_max_chars,
                            log_dir=log_dir,
                        ),
                        False, None,
                    )
            return f"[ERROR] {member} 会话续接失败并已重建后仍失败", False, None
    except (ValueError, OSError) as exc:
        return f"[ERROR] 会话绑定失败: {exc}", False, None


def _pi_session_messages(path: Path) -> list[dict[str, Any]]:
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
                if isinstance(event, dict) and event.get("type") == "message":
                    message = event.get("message")
                    if isinstance(message, dict):
                        rows.append(message)
    except OSError:
        return []
    return rows


def _pi_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part.strip()).strip()


def _pi_message_has_tool_call(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "toolCall" for block in content
    )


def _dispatch_interactive_pi_terminal(
    member: str,
    prompt: str,
    *,
    cwd: str,
    timeout_sec: int | None,
    team: dict[str, Any],
    meta: dict[str, Any],
    task_kind: str | None,
    task_profile: str | None,
    allow_cache: bool = False,
) -> str:
    """Open a visible macOS Terminal running interactive pi, lock it, inject prompt, read result."""
    pi_bin = resolve_bin("pi", default_path="~/.local/bin/pi") or shutil.which("pi")
    if not pi_bin:
        raise ValueError("未找到 pi 可执行文件，无法打开交互式终端")
    session_id = str(uuid.uuid4())
    model = meta.get("model")
    effort = meta.get("effective_effort")
    args = [str(pi_bin), "--approve", "--session-id", session_id]
    if isinstance(model, str) and model and model != "gemini-flash":
        args.extend(["--provider", "gemini-app", "--model", model])
    if isinstance(effort, str) and effort and model != "gemini-flash":
        args.extend(["--thinking", effort])
    command_line = f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"
    prompt_line = str(prompt).strip()
    if not prompt_line:
        raise ValueError("交互式终端派单 prompt 不能为空")

    attempt_id: str | None = None
    terminal_id: str | None = None
    macos_window_id: str | None = None
    started = time.perf_counter()
    try:
        attempt_id = _budget_begin(
            member, team, prompt=prompt_line, meta=effective_meta,
            task_kind=task_kind, task_profile=task_profile, source="dispatch_cli_interactive",
        )
        fields = terminal_io.open_new_terminal(command_line)
        macos_window_id = str(fields["macos_window_id"])
        terminal_id = fields.get("term_session_id") or f"macos:{macos_window_id}"
        terminal_io.acquire_terminal_lock(
            terminal_id,
            member=member,
            session="macos_terminal",
            window_id=macos_window_id,
            window_name=f"pi-{session_id[:8]}",
            attempt=session_id,
            macos_window_id=macos_window_id,
            tty=fields.get("tty"),
            term_session_id=fields.get("term_session_id"),
        )
        terminal_io.update_terminal_lock(
            terminal_id,
            pi_session_id=session_id,
            model=model,
            effective_effort=effort,
            task_kind=task_kind,
            cwd=cwd,
            prompt_chars=len(prompt),
        )
        logger.info(
            "dispatch_cli interactive terminal member=%s macos_window=%s tty=%s terminal_id=%s pi_session=%s",
            member, macos_window_id, fields.get("tty"), terminal_id, session_id,
        )
        ready_deadline = time.monotonic() + 10.0
        while time.monotonic() < ready_deadline:
            screen = terminal_io.read_terminal_contents(macos_window_id)
            if screen and ("❯" in screen or "╭" in screen or "pi" in screen.lower()):
                break
            time.sleep(0.2)
        time.sleep(0.3)
        terminal_io.send_terminal_input(macos_window_id, prompt_line)
        session_file = terminal_io.wait_pi_session_file(session_id, timeout=10.0)
        deadline = time.monotonic() + timeout_sec if timeout_sec is not None else None
        reply_text = ""
        reply_usage: dict[str, Any] = {}
        found_user = False
        while deadline is None or time.monotonic() < deadline:
            rows = _pi_session_messages(session_file) if session_file is not None and session_file.is_file() else []
            for message in rows:
                role = message.get("role")
                if role == "user" and not found_user:
                    found_user = True
                    continue
                if role != "assistant" or not found_user:
                    continue
                text = _pi_message_text(message)
                if text and not _pi_message_has_tool_call(message):
                    reply_text = text
                    if isinstance(message.get("usage"), dict):
                        reply_usage = message["usage"]
                    break
            if reply_text:
                break
            time.sleep(0.25)
        if not reply_text:
            _budget_finish(
                attempt_id, outcome="timeout",
                duration_ms=(time.perf_counter() - started) * 1000,
                error=f"timeout>{timeout_sec}s",
            )
            attempt_id = None
            return f"[ERROR] {member} 执行超时（>{timeout_sec}s）\n[session_id: {session_id}]"
        usage = None
        if reply_usage:
            usage = {
                "input_tokens": reply_usage.get("input", reply_usage.get("input_tokens")),
                "output_tokens": reply_usage.get("output", reply_usage.get("output_tokens")),
                "cached_input_tokens": reply_usage.get("cacheRead", reply_usage.get("cached_input_tokens")),
            }
            usage = {k: v for k, v in usage.items() if isinstance(v, (int, float))}
        _budget_finish(
            attempt_id, outcome="ok", output=reply_text,
            duration_ms=(time.perf_counter() - started) * 1000,
            usage=usage or None,
        )
        attempt_id = None
        return f"{reply_text}\n\n[session_id: {session_id}]"
    except Exception as exc:
        if attempt_id is not None:
            _budget_finish(
                attempt_id, outcome="error",
                duration_ms=(time.perf_counter() - started) * 1000,
                error=str(exc),
            )
        if is_resume and session_lock_acquired:
            raise ValueError(_strict_resume_error(session_id, task_error)) from exc
        if isinstance(exc, (ValueError, OSError)):
            raise
        raise ValueError(f"交互式终端派单失败: {exc}") from exc
    finally:
        if terminal_id is not None:
            try:
                terminal_io.release_terminal_lock(terminal_id)
            except Exception as exc:
                logger.warning("terminal lock release failed terminal=%s err=%s", terminal_id, exc)


def _content_text(content: Any) -> str:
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


def _jsonl_rows(path: Path) -> list[dict[str, Any]]:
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


def _deepseek_rows(path: Path) -> list[dict[str, Any]]:
    zstd = shutil.which("zstd")
    if not zstd:
        return []
    try:
        proc = subprocess.run([zstd, "-dc", str(path)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    rows = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            rows.append(event)
    return rows


def _snapshot_paths(pattern: str) -> set[str]:
    return {str(path) for path in Path.home().glob(pattern) if path.is_file()}


def _new_path(before: set[str], pattern: str, *, min_mtime: float = 0.0) -> Path | None:
    candidates = []
    for path in Path.home().glob(pattern):
        if not path.is_file() or str(path) in before:
            continue
        try:
            if path.stat().st_mtime >= min_mtime:
                candidates.append(path)
        except OSError:
            continue
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.stat().st_mtime)


def _interactive_command(
    protocol: str,
    *,
    executable: str | None,
    meta: dict[str, Any],
    cwd: str,
    session_id: str,
    resume: bool = False,
    resume_file: Path | None = None,
) -> str:
    model = meta.get("model")
    effort = meta.get("effective_effort")
    if protocol == "pi":
        pi_bin = resolve_bin("pi", default_path="~/.local/bin/pi") or shutil.which("pi")
        if not pi_bin:
            raise ValueError("未找到 pi 可执行文件，无法打开交互式终端")
        args = [str(pi_bin), "--approve"]
        args.extend(["--session", str(resume_file)] if resume_file else ["--session-id", session_id])
        if isinstance(model, str) and model and model != "gemini-flash":
            args.extend(["--provider", "gemini-app", "--model", model])
        if isinstance(effort, str) and effort and model != "gemini-flash":
            args.extend(["--thinking", effort])
    elif protocol == "deepseek":
        # The interactive launcher uses the permissions configured in the CLI.
        ds_bin = executable or resolve_bin("ds", default_path="/usr/local/bin/ds") or "ds"
        args = [str(ds_bin)]
        if resume:
            args.extend(["--resume", session_id])
    elif protocol == "claude":
        args = [str(executable or "claude")]
        if isinstance(model, str) and model:
            args.extend(["--model", model])
        if isinstance(effort, str) and effort:
            args.extend(["--effort", effort])
        if resume:
            args.extend(["--resume", session_id])
        else:
            args.extend(["--session-id", session_id])
    elif protocol == "codex":
        args = [str(executable or "codex")]
        if isinstance(model, str) and model:
            args.extend(["-m", model])
        if isinstance(effort, str) and effort:
            args.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if resume:
            args.extend(["resume", session_id])
    elif protocol == "agy":
        args = [str(executable or "agy"), "--mode", "auto"]
        if isinstance(model, str) and model:
            args.extend(["--model", model])
        if isinstance(effort, str) and effort:
            args.extend(["--effort", effort])
        if resume:
            args.extend(["--resume", session_id])
    else:
        raise ValueError(f"不支持交互终端协议的成员: {protocol!r}")
    return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"


def _find_task_session_file(protocol: str, session_id: str, entry: dict[str, Any] | None = None) -> Path | None:
    sessions.validate_session_id(session_id)
    home = Path.home()
    if protocol == "agy":
        # Only accept the canonical DB for this ID, never a stored path or a WAL/SHM sidecar.
        root = home.resolve() / ".gemini" / "antigravity" / "conversations"
        path = root / f"{session_id}.db"
        try:
            return path if path.resolve() == path and path.is_file() else None
        except (OSError, RuntimeError):
            return None
    candidates: list[Path] = []
    if isinstance(entry, dict) and isinstance(entry.get("session_file"), str) and entry["session_file"]:
        candidates.append(Path(entry["session_file"]))
    patterns = {
        "pi": f".pi/agent/sessions/*/*_{session_id}.jsonl",
        "deepseek": f".deepseek/sessions/*/{session_id}/session.v4.jsonl.zstd",
        "claude": f".claude/projects/*/{session_id}.jsonl",
        "codex": f".codex/sessions/**/*{session_id}*.jsonl",
    }
    pattern = patterns.get(protocol)
    if pattern:
        candidates.extend(home.glob(pattern))
    matches = []
    for path in candidates:
        if protocol == "pi" and not path.name.endswith(f"_{session_id}.jsonl"):
            continue
        try:
            if path.is_file():
                matches.append(path.resolve())
        except OSError:
            continue
    if protocol == "pi" and len(set(matches)) > 1:
        raise ValueError(_strict_resume_error(session_id, "找到多个 Pi 会话文件"))
    return matches[0] if matches else None


def _agy_resume_file(session_id: str) -> Path:
    path = _find_task_session_file("agy", session_id)
    if path is None:
        raise ValueError(_strict_resume_error(session_id, "找不到 agy 会话 DB"))
    try:
        with path.open("rb") as handle:
            header = handle.read(100)
    except OSError as exc:
        raise ValueError(_strict_resume_error(session_id, "agy 会话 DB 文件头不可读")) from exc
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00"):
        raise ValueError(_strict_resume_error(session_id, "agy 会话 DB 文件头无效"))
    return path


def _pi_resume_file(session_id: str, entry: dict[str, Any], cwd: str) -> Path:
    path = _find_task_session_file("pi", session_id, entry)
    if path is None:
        raise ValueError(_strict_resume_error(session_id, "找不到 Pi 会话文件"))
    # Pi can initialize an empty file even when using --session with a path.
    try:
        with path.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline(65536))
    except (OSError, ValueError) as exc:
        raise ValueError(_strict_resume_error(session_id, "Pi 会话文件头不可读")) from exc
    if not isinstance(header, dict) or header.get("type") != "session" or header.get("id") != session_id:
        raise ValueError(_strict_resume_error(session_id, "Pi 会话文件头的 session_id 不匹配"))
    source_cwd = header.get("cwd")
    if source_cwd is not None and (not isinstance(source_cwd, str) or Path(source_cwd).resolve() != Path(cwd).resolve()):
        raise ValueError(_strict_resume_error(session_id, f"Pi 会话文件的 cwd 不匹配: {source_cwd}"))
    return path


def _squash_text(text: Any) -> str:
    return " ".join(str(text or "").split())


def _prompt_matches(text: Any, prompt_squash: str) -> bool:
    return bool(prompt_squash) and prompt_squash in _squash_text(text)


def _extract_agy_terminal_reply(screen: str, wire_prompt: str) -> str:
    """Extract the latest assistant reply rendered in Antigravity CLI TUI."""
    if not screen or not wire_prompt:
        return ""
    lines = screen.splitlines()
    marker = wire_prompt.strip().splitlines()[0].strip()
    if not marker:
        return ""
    prompt_idx = -1
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if stripped.startswith(">") and marker in stripped:
            prompt_idx = idx
            break
    if prompt_idx < 0:
        return ""
    collected: list[str] = []
    for raw in lines[prompt_idx + 1:]:
        stripped = raw.strip()
        if stripped and set(stripped) <= {"─", "━", "-"} and len(stripped) >= 10:
            break
        if any(
            skip in stripped
            for skip in ("Generating...", "esc to cancel", "? for shortcuts", "Tip: Press shift+tab")
        ):
            continue
        collected.append(raw.rstrip())
    reply = "\n".join(collected).strip()
    return reply


def _dispatch_interactive_terminal(
    member: str,
    prompt: str,
    *,
    protocol: str,
    executable: str | None,
    cwd: str,
    timeout_sec: int | None,
    team: dict[str, Any],
    meta: dict[str, Any],
    task_kind: str | None,
    task_profile: str | None,
    task_id: str | None = None,
    fresh_session: bool = False,
    allow_cache: bool = False,
    _budget_attempt_id: str | None = None,
    worker_member: str | None = None,
    main_identity: tuple[str, str] | None = None,
) -> str:
    """Open a visible macOS Terminal running an interactive worker TUI, lock, inject, and return result."""
    if not isinstance(fresh_session, bool):
        raise ValueError("fresh_session 必须为布尔值")
    normalized_task_id = sessions.normalize_task_id(task_id)
    mode = "terminal-default" if protocol in ("codex", "deepseek") else sessions.worker_mode(member, {})
    worker_member = worker_member or member
    resume_entry = None
    resume_file: Path | None = None
    if normalized_task_id is not None and not fresh_session:
        resume_entry = sessions.select_task_session(
            normalized_task_id, worker=member, worker_member=worker_member, protocol=protocol,
            mode=mode, cwd=cwd, model=meta.get("model"), effort=meta.get("effective_effort"),
            keep_terminal_route=True,
        )
        if resume_entry is not None:
            resume_sid = resume_entry["session_id"]
            resume_file = (
                _pi_resume_file(resume_sid, resume_entry, cwd) if protocol == "pi"
                else _find_task_session_file(protocol, resume_sid, resume_entry)
            )
            if resume_file is None:
                raise ValueError(_strict_resume_error(resume_sid, "找不到交互终端会话文件"))
    session_id = str(resume_entry["session_id"]) if resume_entry is not None else str(uuid.uuid4())
    is_resume = resume_entry is not None
    effective_meta = dict(meta)
    resume_model_note: str | None = None
    if resume_entry is not None:
        stored_model = resume_entry.get("model")
        stored_effort = resume_entry.get("effort")
        if protocol == "pi" and task_kind == "novel_writing":
            if stored_model != meta.get("model") or stored_effort != meta.get("effective_effort"):
                resume_model_note = "resume_novel_route"
        elif stored_model or stored_effort:
            if (
                (stored_model and stored_model != meta.get("model"))
                or (stored_effort and stored_effort != meta.get("effective_effort"))
            ):
                resume_model_note = (
                    f"resume_model_override:{meta.get('model')}/{meta.get('effective_effort')}"
                    f"->{stored_model}/{stored_effort}"
                )
                logger.warning(
                    "interactive resume model mismatch task=%s stored=%s/%s current=%s/%s; keeping stored",
                    normalized_task_id, stored_model, stored_effort,
                    meta.get("model"), meta.get("effective_effort"),
                )
            if stored_model:
                effective_meta["model"] = stored_model
            if stored_effort:
                effective_meta["effective_effort"] = stored_effort
    command_line = _interactive_command(
        protocol, executable=executable, meta=effective_meta, cwd=cwd,
        session_id=session_id, resume=is_resume, resume_file=resume_file,
    )
    prompt_line = str(prompt).strip()
    if not prompt_line:
        raise ValueError("交互式终端派单 prompt 不能为空")
    prompt_squash = _squash_text(prompt_line)
    cache_key: str | None = None
    use_cache = allow_cache and not (normalized_task_id and fresh_session)
    if use_cache and cache.cacheable_task_kind(task_kind) and cache.enabled(team):
        try:
            from .cli import workspace_fingerprint
            cache_key = cache.make_key(
                member=member,
                model=effective_meta.get("model"),
                effort=effective_meta.get("effective_effort"),
                task_kind=task_kind,
                task_profile=task_profile,
                prompt=prompt_line,
                cwd=str(Path(cwd).resolve()) if isinstance(cwd, (str, Path)) else str(cwd),
                workspace_fingerprint=workspace_fingerprint(),
                task_id=normalized_task_id,
            )
            hit = cache.lookup(cache_key, team)
        except Exception as exc:
            logger.warning("interactive cache lookup skipped member=%s err=%s", member, exc)
            hit = None
        if hit is not None:
            if _budget_attempt_id is not None:
                _budget_finish(
                    _budget_attempt_id, outcome="cache_hit",
                    output=f"{hit['text']}\n\n[cached: true]", cached=True,
                )
            else:
                try:
                    budget.record_cache_hit(
                        task_id=task_id,
                        member=member, team=team, model=effective_meta.get("model"),
                        effective_effort=effective_meta.get("effective_effort"),
                        task_kind=task_kind, task_profile=task_profile,
                        prompt_chars=len(prompt), source="dispatch_cli_interactive",
                    )
                except Exception as exc:
                    logger.warning("interactive cache hit ledger failed member=%s err=%s", member, exc)
            return f"{hit['text']}\n\n[cached: true]"
    started_at = time.time()
    before_deepseek = _snapshot_paths(".deepseek/sessions/*/*/session.v4.jsonl.zstd") if protocol == "deepseek" else set()
    before_codex = _snapshot_paths(".codex/sessions/**/*.jsonl") if protocol == "codex" else set()
    before_agy = _snapshot_paths(".gemini/antigravity/conversations/*.db") if protocol == "agy" else set()
    wait_prompt = {
        "pi": ["❯", "╭", "(gemini-app)"],
        "deepseek": ["说点什么"],
        "claude": ["❯", "Claude"],
        "codex": ["›", "Codex", "codex"],
        "agy": ["? for shortcuts"],
    }.get(protocol, ["❯"])
    reuse_window_id: str | None = None
    reuse_fields: dict[str, Any] = {}
    if resume_entry is not None:
        saved_wid = str(resume_entry.get("macos_window_id") or "")
        if saved_wid and terminal_io.window_exists(saved_wid):
            screen = terminal_io.read_terminal_contents(saved_wid)
            dead_markers = ("[进程已完成]", "进程已被信号", "Process exited", "进程已退出")
            if screen and not any(marker in screen for marker in dead_markers) and any(
                marker.lower() in screen.lower() for marker in wait_prompt
            ):
                if resume_model_note == "resume_novel_route":
                    raise ValueError("旧终端档位与正文路由不一致，请关闭旧窗口后恢复同一任务，或使用 fresh_session=True")
                reuse_window_id = saved_wid
                reuse_fields = {
                    "macos_window_id": saved_wid,
                    "tty": resume_entry.get("tty"),
                    "term_session_id": resume_entry.get("term_session_id") or resume_entry.get("terminal_id"),
                }
    attempt_id: str | None = None
    terminal_id: str | None = None
    macos_window_id: str | None = None
    lock_fields: dict[str, Any] = {}
    resolved_session = session_id
    session_file: Path | None = resume_file
    task_status = "error"
    task_error: str | None = None
    task_note: str | None = resume_model_note or ("fresh_session" if fresh_session else None)
    context_tokens: int | None = None
    user_interjected = False
    interjection_policy = os.environ.get("COWORK_INTERACTIVE_INTERJECTION_POLICY", "warn").strip().lower()
    visible_fields: dict[str, Any] = {}
    session_lock_cm = None
    session_lock_acquired = False
    abort_terminal = False
    stall_sec = 300
    raw_stall = os.environ.get("COWORK_INTERACTIVE_STALL_SEC")
    if raw_stall is not None:
        try:
            stall_sec = int(raw_stall.strip())
        except ValueError:
            pass
    started = time.perf_counter()
    try:
        session_lock_cm = sessions.dispatch_session_lock(
            protocol, session_id, task_id=normalized_task_id, member=member,
        )
        session_lock_cm.__enter__()
        session_lock_acquired = True
        attempt_id = _budget_begin(
            member, team, prompt=prompt_line, meta=effective_meta,
            task_kind=task_kind, task_profile=task_profile, source="dispatch_cli_interactive",
            task_id=normalized_task_id, session_id=session_id,
            attempt_id=_budget_attempt_id,
        )
        if reuse_window_id is not None:
            fields = dict(reuse_fields)
            logger.info(
                "dispatch_cli interactive terminal reuse member=%s protocol=%s macos_window=%s session=%s",
                member, protocol, reuse_window_id, session_id,
            )
        else:
            fields = terminal_io.open_new_terminal(command_line)
        visible_fields = dict(fields)
        macos_window_id = str(fields["macos_window_id"])
        terminal_id = fields.get("term_session_id") or f"macos:{macos_window_id}"
        terminal_io.acquire_terminal_lock(
            terminal_id,
            member=member,
            session="macos_terminal",
            window_id=macos_window_id,
            window_name=f"{protocol}-{session_id[:8]}",
            attempt=session_id,
            macos_window_id=macos_window_id,
            tty=fields.get("tty"),
            term_session_id=fields.get("term_session_id"),
        )
        terminal_io.update_terminal_lock(
            terminal_id, protocol=protocol, model=meta.get("model"),
            effective_effort=meta.get("effective_effort"), task_kind=task_kind,
            cwd=cwd, prompt_chars=len(prompt), session_id=session_id,
            pi_session_id=session_id if protocol == "pi" else None,
        )
        logger.info(
            "dispatch_cli interactive terminal member=%s protocol=%s macos_window=%s tty=%s terminal_id=%s session=%s",
            member, protocol, macos_window_id, fields.get("tty"), terminal_id, session_id,
        )
        ready_timeout = 25.0 if protocol == "deepseek" else 12.0
        ready_deadline = time.monotonic() + ready_timeout
        ready_matched = False
        while time.monotonic() < ready_deadline:
            screen = terminal_io.read_terminal_contents(macos_window_id)
            lowered = screen.lower()
            if protocol == "deepseek":
                if (
                    screen
                    and any(marker.lower() in lowered for marker in wait_prompt)
                    and "正在启动" not in screen
                    and "检测中" not in screen
                ):
                    ready_matched = True
                    break
            elif screen and any(marker.lower() in lowered for marker in wait_prompt):
                ready_matched = True
                break
            time.sleep(0.2)
        if protocol == "deepseek" and not ready_matched:
            error_text = f"DeepSeek 交互终端启动超时（{int(ready_timeout)}s 内未进入输入就绪态）"
            abort_terminal = True
            raise RuntimeError(error_text)
        time.sleep(0.4)
        baseline_rows = 0
        if resume_file is not None and resume_file.is_file():
            baseline_rows = len(_deepseek_rows(resume_file) if protocol == "deepseek" else _jsonl_rows(resume_file))
        wire_prompt = prompt_line
        if protocol in ("deepseek", "agy") and (len(prompt_line) > 300 or (protocol == "agy" and "\n" in prompt_line)):
            # 超长/多行 prompt 落盘为文件，仅向交互 TUI 发送单行短指令，规避 bracketed paste 吞回车与截断
            prompt_dir = ROOT / "state" / "terminal" / "prompts"
            prompt_dir.mkdir(parents=True, exist_ok=True)
            prompt_file = prompt_dir / f"{protocol}-{session_id[:12]}-{int(started_at * 1000)}.md"
            prompt_file.write_text(prompt_line + "\n", encoding="utf-8")
            wire_prompt = f"请先读取文件 {prompt_file} 并严格按其中全部要求完成任务。"
            prompt_squash = _squash_text(wire_prompt)
        terminal_io.send_terminal_input(macos_window_id, wire_prompt)
        if protocol in ("deepseek", "agy"):
            time.sleep(0.4)
        if protocol != "pi" or "\n" in wire_prompt:
            terminal_io.submit_terminal_input(macos_window_id)
            if protocol == "deepseek":
                def _deepseek_turn_accepted() -> bool:
                    screen_now = terminal_io.read_terminal_contents(macos_window_id)
                    if any(
                        word in screen_now
                        for word in ("思考", "Working", "esc 中断", "读取", "执行", "/1.0M", "缓存 ", "≈¥")
                    ):
                        return True
                    if _new_path(
                        before_deepseek, ".deepseek/sessions/*/*/session.v4.jsonl.zstd", min_mtime=started_at - 1
                    ) is not None:
                        return True
                    if resume_file is not None and resume_file.is_file():
                        if len(_deepseek_rows(resume_file)) > baseline_rows:
                            return True
                    return False

                accepted = False
                for attempt in range(3):
                    for _ in range(6):
                        time.sleep(0.25)
                        if _deepseek_turn_accepted():
                            accepted = True
                            break
                    if accepted:
                        break
                    if attempt < 2:
                        terminal_io.submit_terminal_input(macos_window_id)
                if not accepted:
                    error_text = "DeepSeek 交互终端未受理输入（可能卡在确认弹窗或粘贴态，已中止防卡死）"
                    abort_terminal = True
                    raise RuntimeError(error_text)

        if protocol == "pi":
            session_file = terminal_io.wait_pi_session_file(session_id, timeout=12.0)
        deadline = time.monotonic() + timeout_sec if timeout_sec is not None else None
        pi_usage = None
        pi_messages_before_recovery: list[dict[str, Any]] = []
        recovery_code = None
        reply_text = ""
        reply_usage: dict[str, Any] | None = None
        error_text: str | None = None
        codex_task_complete = False
        found_user = False
        resolved_session = session_id
        last_resume_screen_check = 0.0
        last_progress = time.monotonic()
        last_screen = terminal_io.read_terminal_contents(macos_window_id)
        last_file_sig: tuple[int, int] | None = None
        last_screen_check = time.monotonic()
        while deadline is None or time.monotonic() < deadline:
            now = time.monotonic()
            file_sig: tuple[int, int] | None = None
            if session_file is not None and session_file.is_file():
                try:
                    stat_result = session_file.stat()
                    file_sig = (stat_result.st_size, stat_result.st_mtime_ns)
                except OSError:
                    pass
            if file_sig != last_file_sig:
                if last_file_sig is not None or file_sig is not None:
                    last_progress = now
                last_file_sig = file_sig
            if now - last_screen_check >= 1.0:
                last_screen_check = now
                screen_sig = terminal_io.read_terminal_contents(macos_window_id)
                if screen_sig != last_screen:
                    last_screen = screen_sig
                    last_progress = now
            if stall_sec > 0 and now - last_progress > stall_sec:
                error_text = f"会话超过 {stall_sec}s 无新进展（可能卡住/停滞）"
                abort_terminal = True
                break
            if protocol == "deepseek" and is_resume and time.monotonic() - last_resume_screen_check >= 1.0:
                last_resume_screen_check = time.monotonic()
                screen_now = terminal_io.read_terminal_contents(macos_window_id)
                if "cannot resume session" in screen_now or "没能打开" in screen_now or "进程已完成" in screen_now:
                    error_text = "DeepSeek 会话恢复失败（原终端可能仍占用该会话）"
                    abort_terminal = True
                    break
            if protocol == "pi":
                if session_file is not None and session_file.is_file():
                    # Re-scan the current turn only. A previous poll may already have found the user.
                    found_user = False
                    pi_messages = []
                    rows = _jsonl_rows(session_file)
                    for event in rows[baseline_rows:]:
                        if event.get("type") != "message":
                            continue
                        message = event.get("message") or {}
                        role = message.get("role")
                        if role == "user":
                            user_text = _content_text(message.get("content"))
                            if not found_user:
                                if _prompt_matches(user_text, prompt_squash):
                                    found_user = True
                            elif user_text and not _prompt_matches(user_text, prompt_squash):
                                user_interjected = True
                            continue
                        if role == "assistant" and found_user:
                            pi_messages.append(message)
                    dispatch_messages = pi_messages_before_recovery + pi_messages
                    pi_usage = sessions.pi_usage(dispatch_messages)
                    context_tokens = sessions.pi_context_tokens(dispatch_messages)
                    latest = pi_messages[-1] if pi_messages else {}
                    stop = latest.get("stopReason")
                    if stop in ("error", "aborted"):
                        reason = str(latest.get("errorMessage") or stop)
                        code = _pi_recovery_code(reason) if stop == "error" else None
                        if worker_member == "xiaolongbao" and code and not recovery_code and not user_interjected:
                            if deadline is not None and time.monotonic() >= deadline:
                                break
                            recovery_prompt = _pi_recovery_prompt(code)
                            terminal_io.send_terminal_input(macos_window_id, recovery_prompt)
                            recovery_code = code
                            pi_messages_before_recovery = pi_messages
                            baseline_rows = len(rows)
                            prompt_squash = _squash_text(recovery_prompt)
                            last_progress = time.monotonic()
                            cache_key = None
                            note = f"auto_resume:{code}"
                            task_note = f"{task_note}; {note}" if task_note else note
                            logger.info("Pi auto resume task_id=%s session=%s code=%s", normalized_task_id, session_id, code)
                            continue
                        error_text = reason
                        break
                    if not _pi_message_has_tool_call(latest):
                        reply_text = _pi_message_text(latest)
                    if reply_text:
                        break
            elif protocol == "deepseek":
                if session_file is None:
                    candidate = _new_path(before_deepseek, ".deepseek/sessions/*/*/session.v4.jsonl.zstd", min_mtime=started_at - 1)
                    if candidate is not None:
                        session_file = candidate
                if session_file is not None and session_file.is_file():
                    resolved_session = session_file.parent.name
                    for event in _deepseek_rows(session_file)[baseline_rows:]:
                        kind = event.get("type")
                        data = event.get("data") or {}
                        if kind == "user/message":
                            text = _content_text(data.get("content"))
                            source_kind = (data.get("source") or {}).get("kind")
                            if not found_user:
                                if _prompt_matches(text, prompt_squash):
                                    found_user = True
                            elif source_kind in (None, "user") and text and not _prompt_matches(text, prompt_squash):
                                user_interjected = True
                        elif kind == "assistant/message" and found_user:
                            message = data.get("message") or {}
                            text = _content_text(message.get("content"))
                            if text:
                                reply_text = text
                        elif kind == "turn/end" and found_user:
                            reason = data.get("reason") or {}
                            if reason.get("kind") != "completed":
                                error_text = f"turn ended: {reason.get('kind') or reason}"
                            break
                    if reply_text or error_text:
                        break
            elif protocol == "claude":
                if session_file is None:
                    matches = sorted(Path.home().glob(f".claude/projects/*/{session_id}.jsonl"))
                    if matches:
                        session_file = matches[0]
                if session_file is not None and session_file.is_file():
                    for row in _jsonl_rows(session_file)[baseline_rows:]:
                        kind = row.get("type")
                        message = row.get("message") or {}
                        if kind == "user":
                            text = _content_text(message.get("content"))
                            if not found_user:
                                if _prompt_matches(text, prompt_squash):
                                    found_user = True
                            elif text and not _prompt_matches(text, prompt_squash):
                                user_interjected = True
                        elif kind == "assistant" and found_user:
                            text = _content_text(message.get("content"))
                            if text:
                                reply_text = text
                            stop = message.get("stop_reason")
                            if stop in ("end_turn", "max_tokens", "stop_sequence"):
                                usage = message.get("usage")
                                if isinstance(usage, dict):
                                    reply_usage = {
                                        "input_tokens": usage.get("input_tokens"),
                                        "output_tokens": usage.get("output_tokens"),
                                        "cached_input_tokens": usage.get("cache_read_input_tokens"),
                                    }
                                error_text = None
                                break
                    if reply_text and session_file is not None:
                        rows = _jsonl_rows(session_file)[baseline_rows:]
                        if any(
                            (row.get("type") == "assistant")
                            and ((row.get("message") or {}).get("stop_reason") in ("end_turn", "max_tokens", "stop_sequence"))
                            for row in rows
                            if found_user
                        ):
                            break
            elif protocol == "codex":
                if session_file is None:
                    session_file = _new_path(before_codex, ".codex/sessions/**/*.jsonl", min_mtime=started_at - 1)
                if session_file is not None and session_file.is_file():
                    # Each poll re-reads the rollout, so match the current prompt again.
                    found_user = False
                    latest_assistant_text = ""
                    for row in _jsonl_rows(session_file)[baseline_rows:]:
                        kind = row.get("type")
                        payload = row.get("payload") or {}
                        if kind == "session_meta":
                            value = payload.get("session_id") or payload.get("id")
                            if isinstance(value, str) and value:
                                resolved_session = value
                        elif kind == "response_item" and payload.get("type") == "message":
                            role = payload.get("role")
                            text = _content_text(payload.get("content"))
                            if role == "user":
                                if not found_user:
                                    if _prompt_matches(text, prompt_squash):
                                        found_user = True
                                elif text and not _prompt_matches(text, prompt_squash):
                                    user_interjected = True
                            elif role == "assistant" and found_user and text:
                                latest_assistant_text = text
                        elif kind == "event_msg" and payload.get("type") == "task_complete" and found_user:
                            codex_task_complete = True
                            reply_text = latest_assistant_text
                            error = payload.get("error") or {}
                            last_agent_message = payload.get("last_agent_message")
                            if isinstance(error, dict) and error.get("message"):
                                error_text = str(error["message"])
                            elif isinstance(last_agent_message, str) and last_agent_message.strip():
                                reply_text = last_agent_message.strip()
                            break
                    if codex_task_complete:
                        break
            elif protocol == "agy":
                if session_file is None:
                    candidate = _new_path(before_agy, ".gemini/antigravity/conversations/*.db", min_mtime=started_at - 1)
                    if candidate is not None:
                        session_file = candidate
                        resolved_session = candidate.stem
                screen_now = terminal_io.read_terminal_contents(macos_window_id)
                if screen_now and "esc to cancel" not in screen_now and "? for shortcuts" in screen_now:
                    extracted = _extract_agy_terminal_reply(screen_now, wire_prompt)
                    if extracted:
                        if any(
                            err_marker in extracted
                            for err_marker in ("Eligibility check failed", "⚠ Eligibility Check", "API Error:", "Authentication failed")
                        ):
                            error_text = extracted
                            break
                        reply_text = extracted
                        break
            if user_interjected and interjection_policy == "abort":
                error_text = "检测到用户插话输入，按策略中止派单"
                abort_terminal = True
                break
            time.sleep(0.25)
        if is_resume and resolved_session != session_id:
            error_text = f"返回不同 session_id: {resolved_session}"
            resolved_session, session_file = session_id, resume_file
        if error_text:
            task_status = "error"
            task_error = error_text
            if user_interjected:
                task_note = (task_note + "; " if task_note else "") + "user_interjected"
            abort_terminal = True
            _budget_finish(
                attempt_id, outcome="error", output=reply_text,
                duration_ms=(time.perf_counter() - started) * 1000, error=error_text, usage=pi_usage,
            )
            attempt_id = None
            reason = _strict_resume_error(session_id, error_text) if is_resume else error_text
            return f"[ERROR] {member} 执行失败: {reason}\n[session_id: {resolved_session}]"
        if not reply_text and not codex_task_complete:
            task_status = "timeout"
            abort_terminal = True
            task_error = f"timeout>{timeout_sec}s"
            _budget_finish(
                attempt_id, outcome="timeout",
                duration_ms=(time.perf_counter() - started) * 1000,
                error=f"timeout>{timeout_sec}s", usage=pi_usage,
            )
            attempt_id = None
            reason = _strict_resume_error(session_id, task_error) if is_resume else f"执行超时（>{timeout_sec}s）"
            return f"[ERROR] {member} {reason}\n[session_id: {resolved_session}]"
        usage = {k: v for k, v in (reply_usage or {}).items() if isinstance(v, (int, float))}
        usage_values = [
            usage.get("input_tokens"), usage.get("cached_input_tokens"), usage.get("output_tokens"),
        ]
        total_context = sum(v for v in usage_values if isinstance(v, (int, float)))
        if protocol != "pi" and total_context > 0:
            context_tokens = int(total_context)
        _budget_finish(
            attempt_id, outcome="ok", output=reply_text,
            duration_ms=(time.perf_counter() - started) * 1000,
            usage=pi_usage or usage or None,
        )
        attempt_id = None
        task_status = "completed"
        if user_interjected:
            task_note = (task_note + "; " if task_note else "") + "user_interjected"
            logger.warning("interactive dispatch detected user interjection member=%s session=%s", member, resolved_session)
        result_text = f"{reply_text}\n\n[session_id: {resolved_session}]"
        if user_interjected:
            result_text += "\n[提示: 派单期间终端检测到用户插话输入，回复可能受影响]"
        if cache_key is not None and not user_interjected:
            try:
                cache.store(
                    cache_key, text=reply_text, member=member,
                    model=effective_meta.get("model"), effort=effective_meta.get("effective_effort"),
                    task_kind=task_kind, task_profile=task_profile, team=team,
                )
            except Exception as exc:
                logger.warning("interactive cache store failed member=%s err=%s", member, exc)
        return result_text
    except Exception as exc:
        task_status = "error"
        task_error = str(exc)
        abort_terminal = True
        if attempt_id is not None:
            _budget_finish(
                attempt_id, outcome="error",
                duration_ms=(time.perf_counter() - started) * 1000,
                error=str(exc),
            )
        if isinstance(exc, (ValueError, OSError)):
            raise
        raise ValueError(f"交互式终端派单失败: {exc}") from exc
    finally:
        if normalized_task_id is not None and session_lock_acquired:
            try:
                session_path = session_file or _find_task_session_file(protocol, resolved_session, None)
                if session_path is not None or is_resume:
                    sessions.record_task_session(
                        normalized_task_id,
                        member=member,
                        worker_member=worker_member,
                        mode=mode,
                        owner_main=main_identity if task_status == "completed" else None,
                        protocol=protocol,
                        session_id=resolved_session,
                        session_file=str(session_path) if session_path is not None else None,
                        cwd=cwd,
                        status=task_status,
                        model=effective_meta.get("model"),
                        effort=effective_meta.get("effective_effort"),
                        prompt_chars=len(prompt),
                        context_tokens=context_tokens,
                        error=task_error,
                        note=task_note,
                        terminal_id=terminal_id,
                        macos_window_id=macos_window_id,
                        tty=visible_fields.get("tty"),
                        term_session_id=visible_fields.get("term_session_id"),
                    )
            except Exception as exc:
                logger.warning("task session record failed task_id=%s err=%s", normalized_task_id, exc)
        if terminal_id is not None:
            try:
                if abort_terminal and macos_window_id:
                    try:
                        terminal_io.close_terminal_window(
                            macos_window_id, tty=visible_fields.get("tty"),
                        )
                    except Exception as exc:
                        logger.warning("terminal abort close failed window=%s err=%s", macos_window_id, exc)
                terminal_io.update_terminal_lock(
                    terminal_id,
                    session_id=resolved_session,
                    pi_session_id=resolved_session if protocol == "pi" else None,
                )
                terminal_io.release_terminal_lock(terminal_id)
            except Exception as exc:
                logger.warning("terminal lock release failed terminal=%s err=%s", terminal_id, exc)
        if session_lock_acquired and session_lock_cm is not None:
            try:
                session_lock_cm.__exit__(None, None, None)
            except Exception as exc:
                logger.warning("session lock release failed session=%s err=%s", session_id, exc)


def _dispatch_deepseek_headless(
    member: str,
    command: list[str],
    instruction: str,
    *,
    cwd: str,
    timeout_sec: int | None,
    team: dict[str, Any],
    meta: dict[str, str],
    task_kind: str | None,
    task_profile: str | None,
    task_id: str | None,
    fresh_session: bool,
    allow_cache: bool,
    effective_max_chars: int,
    log_dir: Path | None,
    source: str,
    budget_attempt_id: str | None,
) -> str:
    try:
        if not isinstance(fresh_session, bool):
            raise ValueError("fresh_session 必须为布尔值")
        task_id = sessions.normalize_task_id(task_id)
        mode = meta["permission_mode"]
        with ExitStack() as locks:
            locks.enter_context(sessions.task_dispatch_lock(task_id, member))
            resume_id = None
            if task_id is not None and not fresh_session:
                record = sessions.select_task_session(
                    task_id, worker=member, worker_member="deepseek", protocol="deepseek",
                    mode=mode, cwd=cwd, model=meta["model"], effort=meta["effective_effort"],
                )
                if record is not None:
                    resume_id = record["session_id"]
                    locks.enter_context(sessions.dispatch_session_lock(
                        "deepseek", resume_id, task_id=task_id, member=member,
                    ))
                    # The launcher must consume --patch before any headless app options.
                    permission_index = command.index("--permission-mode")
                    command[permission_index:permission_index] = ["--session-id", resume_id]

            cache_key = None
            # Response-only cache entries cannot create or advance a task session.
            if task_id is None and allow_cache and cache.cacheable_task_kind(task_kind) and cache.enabled(team):
                try:
                    from .cli import workspace_fingerprint
                    cache_key = cache.make_key(
                        member="deepseek",
                        model=meta.get("model"),
                        effort=meta.get("effective_effort"),
                        task_kind=task_kind,
                        task_profile=task_profile,
                        prompt=instruction,
                        cwd=str(Path(cwd).resolve()) if isinstance(cwd, (str, Path)) else str(cwd),
                        workspace_fingerprint=workspace_fingerprint(),
                        task_id=task_id,
                    )
                    hit = cache.lookup(cache_key, team)
                except Exception as exc:
                    logger.warning("DeepSeek cache lookup skipped member=%s err=%s", member, exc)
                    cache_key, hit = None, None
                if hit is not None:
                    logger.info("DeepSeek cache hit member=%s task_kind=%s", member, task_kind)
                    if budget_attempt_id is not None:
                        _budget_finish(budget_attempt_id, outcome="cache_hit", output=hit["text"], cached=True)
                    else:
                        try:
                            budget.record_cache_hit(
                                task_id=task_id,
                                member="deepseek",
                                team=team,
                                model=meta.get("model"),
                                effective_effort=meta.get("effective_effort"),
                                task_kind=task_kind,
                                task_profile=task_profile,
                                prompt_chars=len(instruction),
                                source=source,
                            )
                        except Exception as exc:
                            logger.warning("DeepSeek cache hit ledger failed member=%s err=%s", member, exc)
                    return hit["text"]
            attempt_id = _budget_begin(
                "deepseek", team, prompt=instruction, meta=meta,
                task_kind=task_kind, task_profile=task_profile, source=source,
                task_id=task_id, attempt_id=budget_attempt_id,
            )
            started = time.perf_counter()
            stdout = ""
            unknown_session = False
            try:
                result = subprocess.run(
                    command, cwd=cwd, env=subprocess_env(), input=instruction,
                    capture_output=True, text=True, timeout=timeout_sec,
                )
                stdout = result.stdout
                _, final_text = _extract_deepseek_final_text(stdout, result.returncode)
                outcome = _outcome_from_text(final_text) if result.returncode == 0 else "error"
                error = None if outcome == "ok" else final_text
                if resume_id and error and (stderr := (result.stderr or "").strip()):
                    error = f"{error} {stderr[:300]}"
                    unknown_session = sessions.is_resume_failure(result.returncode, None, stderr)
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout
                outcome, error = "timeout", f"timeout>{timeout_sec}s"
                final_text = f"[ERROR] DeepSeek 执行超时（>{timeout_sec}s）"
            except OSError as exc:
                outcome, error = "error", repr(exc)
                final_text = f"[ERROR] 启动 {command[0]} 失败: {exc}"

            if task_id is not None:
                ids, usage = sessions.parse_deepseek_session_output(stdout)
                session_id = resume_id
                if len(ids) > 1 or (resume_id and ids and ids != {resume_id}):
                    outcome, error = "error", "DeepSeek 返回的 sessionId 不一致"
                    final_text = f"[ERROR] {error}"
                    usage = {}
                elif ids:
                    session_id = next(iter(ids))
                elif outcome == "ok":
                    outcome, error = "error", "DeepSeek 未返回可核验的 sessionId，无法登记任务会话"
                    final_text = f"[ERROR] {error}"
                if resume_id and outcome != "ok":
                    final_text = f"[ERROR] {_strict_resume_error(resume_id, error or final_text)}"
                if session_id is not None:
                    try:
                        path = _find_task_session_file("deepseek", session_id)
                        status = "completed" if outcome == "ok" else outcome
                        if unknown_session and not ids:
                            status = "invalid"
                        sessions.record_task_session(
                            task_id, member=member, protocol="deepseek", worker_member="deepseek",
                            mode=mode, cwd=cwd, session_id=session_id, status=status,
                            model=meta["model"], effort=meta["effective_effort"],
                            session_file=str(path) if path else None, prompt_chars=len(instruction),
                            usage=usage or None, context_tokens=sessions.explicit_context_tokens(usage),
                            error=error, note="resumed" if resume_id else "fresh_session" if fresh_session else None,
                        )
                    except (ValueError, OSError) as exc:
                        if outcome == "ok":
                            outcome = "error"
                        error = f"DeepSeek 任务会话 {session_id} 登记失败: {exc}"
                        final_text = f"{final_text}\n[ERROR] {error}" if final_text.startswith("[ERROR]") else f"[ERROR] {error}"

            if cache_key is not None and outcome == "ok":
                try:
                    cache.store(
                        cache_key, text=final_text, member="deepseek", model=meta.get("model"),
                        effort=meta.get("effective_effort"), task_kind=task_kind,
                        task_profile=task_profile, team=team,
                    )
                except Exception as exc:
                    logger.warning("DeepSeek cache store failed err=%s", exc)
            _budget_finish(
                attempt_id, outcome=outcome, output=final_text,
                duration_ms=(time.perf_counter() - started) * 1000, error=error,
            )
            return _spill_long_output(
                final_text, label=member, max_chars=effective_max_chars, log_dir=log_dir,
            )
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"


def _dispatch_deepseek_channel(
    member: str,
    prompt: str,
    *,
    cwd: str,
    timeout_sec: int | None,
    model: str | None,
    effort: str | None,
    reviewer: str | None,
    task_kind: str | None,
    platform: str,
    fallback_reason: str | None,
    fallback_evidence: str | Path | None,
    channel_fallback_reason: str | None,
    chatgpt_web_evidence: str | Path | None,
    add_dirs: Sequence[str | Path] | None,
    allowed_tools: Sequence[str] | None,
    skip_standard_prompt: bool,
    allow_self_cli: bool,
    max_return_chars: int | None,
    log_dir: Path | None,
    context_files: Sequence[str] | None,
    include_diff: bool,
    main_cli: str | None,
    main_session_id: str | None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    fresh_session: bool = False,
    allow_cache: bool = False,
    task_id: str | None = None,
    _budget_attempt_id: str | None = None,
) -> str:
    try:
        team, _specs, _command, _meta = validate_cli_dispatch(
            member,
            prompt,
            model=model,
            effort=effort,
            reviewer=reviewer,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            allow_self_cli=allow_self_cli,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
        )
        effective_max_chars = _resolve_max_return_chars(max_return_chars, team)
        packed_prompt = _build_packed_prompt(
            prompt,
            context_files=context_files,
            include_diff=include_diff,
            cwd=cwd,
        )
    except ValueError as exc:
        return f"[ERROR] {exc}"

    mode = _deepseek_channel_permission_mode(member, team)
    try:
        quota.check_available("deepseek", team=team)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    spec = _deepseek_spec(team)
    executable = resolve_bin(spec["executable"], default_path=spec["default_path"])
    if not executable and spec["fallback_executable"]:
        executable = resolve_bin(spec["fallback_executable"])
    if not executable:
        return "[ERROR] 未找到 ds 或 deepseek 可执行文件"

    instruction = _deepseek_instruction(packed_prompt)
    try:
        instruction = apply_standard_prompt(
            "deepseek",
            instruction,
            task_kind=task_kind,
            read_only=(mode == "read-only"),
            skip_standard_prompt=skip_standard_prompt,
            team=team,
        )
    except ValueError as exc:
        return f"[ERROR] {exc}"

    command, meta = build_deepseek_command(
        executable,
        effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        task_kind=task_kind,
        team=team,
        permission_mode=mode,
    )
    logger.info(
        "dispatch_cli member=%s model=%s effort=%s mode=%s cwd=%s",
        member,
        meta["model"],
        meta["effort"],
        mode,
        cwd,
    )
    return _dispatch_deepseek_headless(
        member, command, instruction, cwd=cwd, timeout_sec=timeout_sec,
        team=team, meta=meta, task_kind=task_kind, task_profile=task_profile,
        task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
        effective_max_chars=effective_max_chars, log_dir=log_dir,
        source="dispatch_cli_deepseek", budget_attempt_id=_budget_attempt_id,
    )


def dispatch_cli(
    member: str,
    prompt: str,
    cwd: str = DEFAULT_CWD,
    timeout_sec: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    *,
    transport_debug: bool = False,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    skip_standard_prompt: bool = False,
    allow_cache: bool = False,
    terminal: bool = True,
    allow_self_cli: bool = False,
    max_return_chars: int | None = None,
    log_dir: Path | None = None,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    _background: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    fresh_session: bool = False,
    task_id: str | None = None,
    _budget_attempt_id: str | None = None,
) -> str:
    if member in DEEPSEEK_CHANNELS and not terminal:
        return _dispatch_deepseek_channel(
            member,
            prompt,
            cwd=cwd,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            reviewer=reviewer,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            skip_standard_prompt=skip_standard_prompt,
            allow_self_cli=allow_self_cli,
            max_return_chars=max_return_chars,
            log_dir=log_dir,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
            fresh_session=fresh_session,
            allow_cache=allow_cache,
            task_id=task_id,
            _budget_attempt_id=_budget_attempt_id,
        )
    if timeout_sec is not None and (type(timeout_sec) is not int or timeout_sec <= 0):
        return "[ERROR] timeout_sec 必须为正整数或 None（不限超时）"
    try:
        explicit_main_identity = sessions.normalize_main_identity(main_cli, main_session_id)
        main_identity = explicit_main_identity or (None if _background else sessions.get_active_main())
        team, specs, command, meta = validate_cli_dispatch(
            member, prompt,
            _entry=main_identity[0] if main_identity else "",
            model=model,
            effort=effort,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            fresh_session=fresh_session,
            task_id=task_id,
            reviewer=reviewer,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            allow_self_cli=allow_self_cli,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
        )
        effective_max_chars = _resolve_max_return_chars(max_return_chars, team)
        prompt = _build_packed_prompt(
            prompt,
            context_files=context_files,
            include_diff=include_diff,
            cwd=cwd,
        )
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"

    spec = specs[member]
    timeout_sec = _effective_timeout_sec(spec, timeout_sec)
    try:
        quota.check_available(member, team=team)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    executable = resolve_bin(spec["executable"], default_path=spec["default_path"])
    if not executable:
        return f"[ERROR] 未找到可执行文件: {spec['default_path']}"
    try:
        effective_prompt = apply_standard_prompt(
            member,
            prompt,
            task_kind=task_kind,
            skip_standard_prompt=skip_standard_prompt,
            team=team,
        )
    except ValueError as exc:
        return f"[ERROR] {exc}"
    if effective_prompt.lstrip().startswith("-"):
        return "[ERROR] 注入后的 prompt 不能以 '-' 开头"
    command[0] = executable
    command[-1] = effective_prompt
    prompt = effective_prompt
    env = subprocess_env()
    if transport_debug and member == "codex_ro":
        env["RUST_LOG"] = ("warn,codex_api=debug,reqwest::connect=debug,"
                           "codex_models_manager=debug,codex_core::client=debug")
    if terminal:
        canonical = resolve_member_id(member, team)
        protocol = "deepseek" if canonical == "deepseek" else sessions.protocol_for(spec)
        if protocol is None:
            return f"[ERROR] 成员 {member} 不支持交互终端模式"
        try:
            with sessions.task_dispatch_lock(sessions.normalize_task_id(task_id), member):
                return _dispatch_interactive_terminal(
                    member, effective_prompt, protocol=protocol, executable=executable,
                    cwd=cwd, timeout_sec=timeout_sec, team=team, meta=meta,
                    task_kind=task_kind, task_profile=task_profile,
                    task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
                    _budget_attempt_id=_budget_attempt_id,
                    worker_member=spec.get("member_id"), main_identity=main_identity,
                )
        except (ValueError, OSError) as exc:
            return f"[ERROR] {exc}"
    if explicit_main_identity is not None and not _background:
        try:
            sessions.set_active_main(explicit_main_identity)
        except (ValueError, OSError) as exc:
            return f"[ERROR] 写入活动主会话失败: {exc}"
    protocol = sessions.protocol_for(spec)
    if protocol is not None and (main_identity is not None or task_id is not None):
        try:
            attempt_id = _budget_begin(
                member, team, prompt=effective_prompt, meta=meta,
                task_kind=task_kind, task_profile=task_profile, source="dispatch_cli_bound",
                task_id=task_id, attempt_id=_budget_attempt_id,
            )
        except (ValueError, OSError) as exc:
            return f"[ERROR] {exc}"
        started = time.perf_counter()
        result, cached, dispatch_usage = _dispatch_bound_cli(
            member=member,
            spec=spec,
            specs=specs,
            team=team,
            meta=meta,
            effective_prompt=effective_prompt,
            executable=executable,
            cwd=cwd,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            task_kind=task_kind,
            transport_debug=transport_debug,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            env=env,
            effective_max_chars=effective_max_chars,
            log_dir=log_dir,
            main_identity=main_identity,
            protocol=protocol,
            terminal=terminal,
            fresh_session=fresh_session,
            task_id=task_id,
            allow_cache=allow_cache,
            task_profile=task_profile,
        )
        _budget_finish(
            attempt_id,
            outcome="cache_hit" if cached else _outcome_from_text(result),
            output=result,
            duration_ms=(time.perf_counter() - started) * 1000,
            usage=dispatch_usage,
            cached=cached,
        )
        return result
    if main_identity is not None and protocol is None:
        logger.warning("dispatch_cli member=%s has no session binding protocol; using one-shot", member)
    cache_key = None
    if allow_cache and cache.cacheable_task_kind(task_kind) and cache.enabled(team):
        try:
            from .cli import workspace_fingerprint
            cache_key = cache.make_key(
                member=member,
                model=meta.get("model"),
                effort=meta.get("effective_effort"),
                task_kind=task_kind,
                task_profile=task_profile,
                prompt=effective_prompt,
                cwd=str(Path(cwd).resolve()) if isinstance(cwd, (str, Path)) else str(cwd),
                workspace_fingerprint=workspace_fingerprint(),
                task_id=task_id,
            )
            hit = cache.lookup(cache_key, team)
        except Exception as exc:
            logger.warning("cache lookup skipped member=%s err=%s", member, exc)
            cache_key, hit = None, None
        if hit is not None:
            if _budget_attempt_id is not None:
                _budget_finish(
                    _budget_attempt_id, outcome="cache_hit", output=hit["text"], cached=True,
                )
            else:
                try:
                    budget.record_cache_hit(
                        task_id=task_id,
                        member=member,
                        team=team,
                        model=meta.get("model"),
                        effective_effort=meta.get("effective_effort"),
                        task_kind=task_kind,
                        task_profile=task_profile,
                        prompt_chars=len(effective_prompt),
                        source="dispatch_cli",
                    )
                except Exception as exc:
                    logger.warning("cache hit ledger record failed member=%s err=%s", member, exc)
            return hit["text"]
    logger.info("dispatch_cli member=%s model=%s effort=%s cwd=%s", member, meta["model"], meta["effort"], cwd)
    try:
        attempt_id = _budget_begin(
            member, team, prompt=effective_prompt, meta=meta,
            task_kind=task_kind, task_profile=task_profile, source="dispatch_cli",
            task_id=task_id, attempt_id=_budget_attempt_id,
        )
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"
    started = time.perf_counter()
    try:
        res = _run_command(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            terminal=terminal,
            terminal_label=member,
        )
    except subprocess.TimeoutExpired as exc:
        _budget_finish(
            attempt_id, outcome="timeout",
            duration_ms=(time.perf_counter() - started) * 1000,
            error=f"timeout>{timeout_sec}s",
        )
        message = f"[ERROR] {member} 执行超时（>{timeout_sec}s）"
        if member != "codex_ro":
            return message
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        if transport_debug:
            return message + "\n" + _transport_summary(stderr)
        # Codex echoes the prompt before streaming diagnostics. Exclude that preamble.
        diagnostics = stderr.rsplit("\n" + prompt + "\n", 1)[-1]
        if "invalid peer certificate: UnknownIssuer" in diagnostics:
            message += "；stderr 记录到 invalid peer certificate: UnknownIssuer"
            for line in reversed(diagnostics.splitlines()):
                if "UnknownIssuer" in line:
                    host = re.search(r"(?:https|wss)://(?:[^/\s@]+@)?([a-zA-Z0-9.-]+)(?=[:/?#\s]|$)", line)
                    if host:
                        message += f"；失败端点主机 {host.group(1)}"
                        break
        else:
            message += "；截止超时，stderr 未记录到 UnknownIssuer"
        return message + "；末段日志：" + _codex_progress(stderr, prompt)
    except Exception as exc:
        _budget_finish(
            attempt_id, outcome="error",
            duration_ms=(time.perf_counter() - started) * 1000,
            error=repr(exc),
        )
        return f"[ERROR] 启动 {member} 失败: {exc!r}"

    if res.returncode == 0:
        out = res.stdout.strip() or "(执行完成，无标准输出)"
        if cache_key is not None:
            try:
                cache.store(
                    cache_key,
                    text=out,
                    member=member,
                    model=meta.get("model"),
                    effort=meta.get("effective_effort"),
                    task_kind=task_kind,
                    task_profile=task_profile,
                    team=team,
                )
            except Exception as exc:
                logger.warning("cache store failed member=%s err=%s", member, exc)
        _budget_finish(
            attempt_id, outcome="ok", output=out,
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        return _spill_long_output(out, label=member, max_chars=effective_max_chars, log_dir=log_dir)
    if transport_debug:
        err_out = f"[ERROR] {member} exit={res.returncode}\n" + _transport_summary(res.stderr)
    else:
        err_out = f"[ERROR] {member} exit={res.returncode}\n--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}"
    _budget_finish(
        attempt_id, outcome="error", output=res.stdout,
        duration_ms=(time.perf_counter() - started) * 1000,
        error=f"exit={res.returncode}",
    )
    return _spill_long_output(err_out, label=f"{member}-err", max_chars=effective_max_chars, log_dir=log_dir)


def _deepseek_instruction(task: str) -> str:
    instruction = task.strip() if isinstance(task, str) else ""
    if instruction and "\n" not in instruction:
        path = Path(instruction)
        try:
            if path.is_absolute() and path.is_file():
                return f"请读取并按约束执行本地任务简报：{path}。完成后汇报结果与证据。"
        except OSError:
            pass
    return instruction


def _extract_deepseek_final_text(raw_stdout: str, returncode: int) -> tuple[bool, str]:
    for line in reversed(raw_stdout.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "final":
            reason = event.get("reason") or {}
            if returncode == 0 and reason.get("kind") == "completed":
                return True, (event.get("text") or "").strip() or "(DeepSeek 执行完成，无答复文本)"
            error = reason.get("error") or {}
            detail = error.get("code") or reason.get("kind") or "unknown"
            return False, f"[ERROR] DeepSeek 未完成（exit={returncode}, reason={detail}）"
    return False, f"[ERROR] DeepSeek 未返回结束事件（exit={returncode}）"


def validate_deepseek_dispatch(
    task: str,
    *,
    timeout_sec: int | None = None,
    effort: str | None = None,
    patch_dir: Path | None = None,
    author: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[str, dict[str, Any]]:
    _validate_context_files(context_files)
    instruction = task.strip() if isinstance(task, str) else ""
    if not instruction:
        raise ValueError("DeepSeek 任务不能为空")
    if timeout_sec is not None and (type(timeout_sec) is not int or timeout_sec <= 0):
        raise ValueError("DeepSeek 超时必须为正整数或 None（不限超时）")
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("DeepSeek 派单必须显式指定 task_kind")
    if task_kind != TaskKind.RESEARCH.value and author is None:
        raise ValueError("DeepSeek 非 research 派单必须显式指定 author 以核验跨家族审阅")
    data = load_team()
    if author is not None:
        check_role(
            author=resolve_member_id(author, data),
            reviewer="deepseek",
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            team=data,
        )
    check_dispatch(
        task_kind=task_kind,
        channel="local_cli",
        platform=platform,
        fallback_reason=_resolve_channel_fallback_reason(task_kind, fallback_reason, channel_fallback_reason),
        chatgpt_web_evidence=chatgpt_web_evidence,
    )
    _, meta = build_deepseek_command("", effort, task_kind=task_kind, patch_dir=patch_dir, team=data,
                                task_profile=task_profile, difficulty=difficulty, risk=risk,
                                long_context=long_context, reasoning_insufficient=reasoning_insufficient,
                                same_hypothesis_failures=same_hypothesis_failures,
    )
    validate_prompt_budget(meta["model"], instruction)
    return instruction, data


def dispatch_deepseek(
    task: str,
    cwd: str = DEFAULT_CWD,
    timeout_sec: int | None = None,
    effort: str | None = None,
    *,
    patch_dir: Path | None = None,
    author: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    skip_standard_prompt: bool = False,
    terminal: bool = True,
    allow_cache: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    max_return_chars: int | None = None,
    log_dir: Path | None = None,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    _budget_attempt_id: str | None = None,
) -> str:
    try:
        instruction, data = validate_deepseek_dispatch(
            task,
            timeout_sec=timeout_sec,
            effort=effort,
            patch_dir=patch_dir,
            author=author,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            context_files=context_files,
            include_diff=include_diff,
        )
        effective_max_chars = _resolve_max_return_chars(max_return_chars, data)
        instruction = _build_packed_prompt(
            instruction,
            context_files=context_files,
            include_diff=include_diff,
            cwd=cwd,
        )
    except ValueError as exc:
        return f"[ERROR] {exc}"

    spec = _deepseek_spec(data)
    try:
        quota.check_available("deepseek", team=data)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    executable = resolve_bin(spec["executable"], default_path=spec["default_path"])
    if not executable and spec["fallback_executable"]:
        executable = resolve_bin(spec["fallback_executable"])
    if not executable:
        return "[ERROR] 未找到 ds 或 deepseek 可执行文件"

    instruction = _deepseek_instruction(instruction)
    try:
        instruction = apply_standard_prompt(
            "deepseek",
            instruction,
            task_kind=task_kind,
            read_only=True,
            skip_standard_prompt=skip_standard_prompt,
            team=data,
        )
    except ValueError as exc:
        return f"[ERROR] {exc}"

    command, meta = build_deepseek_command(
        executable,
        effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        task_kind=task_kind,
        patch_dir=patch_dir,
        team=data,
        permission_mode="read-only",
    )
    logger.info("dispatch_deepseek model=%s effort=%s cwd=%s", meta["model"], meta["effort"], cwd)
    if terminal:
        try:
            with sessions.task_dispatch_lock(sessions.normalize_task_id(task_id), "deepseek"):
                return _dispatch_interactive_terminal(
                    "deepseek", instruction, protocol="deepseek", executable=executable,
                    cwd=cwd, timeout_sec=timeout_sec, team=data, meta=meta,
                    task_kind=task_kind, task_profile=task_profile,
                    task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
                    _budget_attempt_id=_budget_attempt_id,
                )
        except (ValueError, OSError) as exc:
            return f"[ERROR] {exc}"
    return _dispatch_deepseek_headless(
        "deepseek", command, instruction, cwd=cwd, timeout_sec=timeout_sec,
        team=data, meta=meta, task_kind=task_kind, task_profile=task_profile,
        task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
        effective_max_chars=effective_max_chars, log_dir=log_dir,
        source="dispatch_deepseek", budget_attempt_id=_budget_attempt_id,
    )


def run_ego_browser(
    args: Sequence[str],
    stdin_text: str | None = None,
    cwd: str = DEFAULT_CWD,
    timeout_sec: int = 120,
) -> str:
    if isinstance(args, (str, bytes)) or not args or not all(isinstance(a, str) and a for a in args):
        return "[ERROR] ego-browser 参数必须为非空字符串列表"
    if timeout_sec <= 0:
        return "[ERROR] ego-browser 超时必须大于 0 秒"

    executable = resolve_bin("ego-browser")
    if not executable:
        return "[ERROR] 未找到 ego-browser 可执行文件"

    cmd = [executable, *args]
    logger.info("run_ego_browser args=%s cwd=%s", list(args), cwd)
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            env=subprocess_env(),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return f"[ERROR] ego-browser 执行超时（>{timeout_sec}s）"
    except OSError as exc:
        return f"[ERROR] 启动 ego-browser 失败: {exc}"

    if result.returncode == 0:
        return (result.stdout or "").strip() or (result.stderr or "").strip() or "(ego-browser 执行完成，无输出)"
    return f"[ERROR] ego-browser exit={result.returncode}\n--- STDOUT ---\n{result.stdout}\n--- STDERR ---\n{result.stderr}"
