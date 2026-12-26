"""DeepSeek (ds / deepseek) CLI protocol adapter."""

from __future__ import annotations

import json
import logging
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Sequence

from ..config import DEEPSEEK_PATCH_DIR, expand_path, load_team as _config_load_team, resolve_active_pm
from ..taxonomy import TaskKind, validate_model_capability
from . import base
from .base import (
    ProviderAdapter,
    check_budget,
    route_reason,
    strict_resume_error,
    worker_route,
)

logger = logging.getLogger("cowork.dispatch")

DEEPSEEK_CHANNEL_MODES = {"deepseek_ro": "read-only", "deepseek_rw": "workspace-write"}
DEEPSEEK_WRITE_TASK_KINDS_FALLBACK = frozenset({TaskKind.CODE.value, TaskKind.SCRIPT.value})
DEEPSEEK_SESSION_PATTERN = ".deepseek/sessions/*/*/session.v4.jsonl.zstd"


def deepseek_spec(team: dict[str, Any] | None = None, *, load_team_fn=None) -> dict[str, Any]:
    data = team if team is not None else (load_team_fn or _config_load_team)()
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


def deepseek_channel_permission_mode(
    channel: str,
    team: dict[str, Any] | None = None,
    *,
    load_team_fn=None,
) -> str:
    expected = DEEPSEEK_CHANNEL_MODES.get(channel)
    if expected is None:
        raise ValueError(f"不支持的 DeepSeek 通道: {channel!r}")
    data = team if team is not None else (load_team_fn or _config_load_team)()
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


def deepseek_write_task_kinds(team: dict[str, Any]) -> frozenset[str]:
    cli_cfg = ((team.get("members") or {}).get("deepseek") or {}).get("cli") or {}
    raw = cli_cfg.get("write_task_kinds")
    if raw is None:
        return DEEPSEEK_WRITE_TASK_KINDS_FALLBACK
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


def deepseek_headless_command(executable: str, meta: dict[str, Any]) -> list[str]:
    """Use the already validated recipe with either the ds launcher or its deepseek fallback."""
    return [
        executable, *(["deepseek"] if Path(executable).name == "ds" else []),
        "--profile", "headless", "--patch", str(DEEPSEEK_PATCH_DIR / f"{meta['effective_effort']}.yml"),
        "--permission-mode", meta["permission_mode"], "--json", "-",
    ]


def build_deepseek_command(
    executable: str,
    effort: str | None = None,
    *,
    task_kind: str | None = None,
    patch_dir: Path | None = None,
    team: dict[str, Any] | None = None,
    permission_mode: str = "read-only",
    main_cli: str | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    load_team_fn=None,
) -> tuple[list[str], dict[str, Any]]:
    if permission_mode not in ("read-only", "workspace-write"):
        raise ValueError(f"不支持的 DeepSeek 权限模式: {permission_mode!r}")
    data_team = team if team is not None else (load_team_fn or _config_load_team)()
    spec = deepseek_spec(data_team)
    allowed = spec.get("worker_effort_levels", spec["effort_levels"])
    fixed_model = str(spec["fixed_model"])
    validate_model_capability(fixed_model, task_kind=task_kind)
    # The active PM has no worker preset requirement. Never adapt a profiled member.
    adaptive = None
    is_pm = task_profile is None and resolve_active_pm(data_team, main_cli=main_cli, required=False) == "deepseek"
    if is_pm or "task_profiles" not in spec:
        check_budget(effort)
    _, routed, clamp_info = worker_route(spec, task_kind, None, dict(
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    ), explicit_effort=effort, adaptive_effort=adaptive[0] if adaptive else None, is_pm=is_pm)
    if effort is not None:
        routed = None
        clamp_info = None
    if effort is None:
        norm_effort = routed or spec["default_effort"]
    elif not isinstance(effort, str) or (norm_effort := effort.strip().lower()) not in allowed:
        raise ValueError(f"不支持的 DeepSeek 思考档: {effort!r}，允许值: {list(allowed)}")
    check_budget(norm_effort)
    validate_model_capability(fixed_model, effort=norm_effort)
    if patch_dir is not None and Path(patch_dir).resolve() != DEEPSEEK_PATCH_DIR.resolve():
        raise ValueError("DeepSeek 仅允许项目内的思考档补丁文件")
    patch_path = DEEPSEEK_PATCH_DIR / f"{norm_effort}.yml"
    if not patch_path.is_file():
        raise ValueError(f"缺少 DeepSeek 思考档补丁文件: {patch_path}")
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
        "route_reason": route_reason(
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
    return deepseek_headless_command(executable, meta), meta


def deepseek_instruction(task: str) -> str:
    instruction = task.strip() if isinstance(task, str) else ""
    if instruction and "\n" not in instruction:
        path = Path(instruction)
        try:
            if path.is_absolute() and path.is_file():
                return f"请读取并按约束执行本地任务简报：{path}。完成后汇报结果与证据。"
        except OSError:
            pass
    return instruction


def extract_deepseek_final_text(raw_stdout: str, returncode: int) -> tuple[bool, str]:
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


class DeepSeekAdapter(ProviderAdapter):
    protocol = "deepseek"
    session_glob_pattern = ".deepseek/sessions/*/{session_id}/session.v4.jsonl.zstd"
    needs_fresh_session_id = False
    uses_output_file = False
    appends_session_suffix = False
    persists_failed_session_id = False
    supports_auto_recovery = False
    def build_headless_command(
        self,
        executable: str,
        effort: str | None = None,
        *,
        task_kind: str | None = None,
        patch_dir: Path | None = None,
        team: dict[str, Any] | None = None,
        permission_mode: str = "read-only",
        main_cli: str | None = None,
        task_profile: str | None = None,
        difficulty: str | None = None,
        risk: str | None = None,
        long_context: bool = False,
        reasoning_insufficient: bool = False,
        same_hypothesis_failures: int = 0,
        load_team_fn=None,
    ) -> tuple[list[str], dict[str, Any]]:
        return build_deepseek_command(
            executable, effort, task_kind=task_kind, patch_dir=patch_dir, team=team,
            permission_mode=permission_mode, main_cli=main_cli,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures, load_team_fn=load_team_fn,
        )

    def build_deepseek_command(self, *args, **kwargs):
        return self.build_headless_command(*args, **kwargs)

    def spec(self, team: dict[str, Any] | None = None, **kwargs):
        return deepseek_spec(team, **kwargs)

    def channel_permission_mode(self, channel: str, team: dict[str, Any] | None = None, **kwargs):
        return deepseek_channel_permission_mode(channel, team, **kwargs)

    def write_task_kinds(self, team: dict[str, Any]):
        return deepseek_write_task_kinds(team)

    def headless_command(self, executable: str, meta: dict[str, Any]):
        return deepseek_headless_command(executable, meta)

    def instruction(self, task: str):
        return deepseek_instruction(task)

    def extract_final_text(self, raw_stdout: str, returncode: int):
        return extract_deepseek_final_text(raw_stdout, returncode)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        kind = str(obj.get("type") or "")
        if kind == "final":
            text = base.extract_event_text(obj.get("text")) or base.extract_event_text(obj)
            if text:
                return text
            reason = obj.get("reason")
            if isinstance(reason, dict):
                error = reason.get("error")
                if isinstance(error, dict):
                    detail = error.get("message") or error.get("code")
                    if isinstance(detail, str) and detail:
                        return detail
                if isinstance(reason.get("kind"), str):
                    return f"final:{reason['kind']}"
        if kind == "status":
            phase = obj.get("phase") or obj.get("status") or "status"
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if usage:
                return (
                    f"{phase} usage "
                    f"in={usage.get('inputTokens', usage.get('input_tokens', 0))} "
                    f"cached={usage.get('cacheReadTokens', usage.get('cached_input_tokens', 0))} "
                    f"out={usage.get('outputTokens', usage.get('output_tokens', 0))}"
                )
            return str(phase)
        if kind == "session":
            return "session started"
        if kind in ("error", "failed"):
            return base.extract_event_text(obj.get("error")) or base.extract_event_text(obj.get("message")) or kind
        return base.extract_event_text(obj) or kind or None

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        # 2026-12-20 用户确认：交互终端模式接受全权限（不强制降为只读）。
        meta = meta or {}
        deepseek_bin = executable or "ds"
        effort = meta.get("effective_effort")
        args = [str(deepseek_bin)]
        if Path(deepseek_bin).name == "deepseek":
            args.extend(["--profile", "deepseek-tui"])
        if effort:
            args.extend(["--patch", str(DEEPSEEK_PATCH_DIR / f"{effort}.yml")])
        if resume:
            base.sessions_module.validate_session_id(session_id)
            args.extend(["--resume", session_id])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

def build_headless_command(*args, **kwargs):
    return DeepSeekAdapter().build_headless_command(*args, **kwargs)
