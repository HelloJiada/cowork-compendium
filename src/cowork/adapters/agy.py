"""Antigravity (agy --print) CLI protocol adapter."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any, Sequence

from ..config import expand_path
from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
    strict_resume_error,
)

# 优先独立 CLI 存储路径，兼容桌面端 Antigravity 会话库。
AGY_SESSION_DB_PATTERN = ".gemini/antigravity-cli/conversations/*.db"
AGY_SESSION_DB_LEGACY_PATTERN = ".gemini/antigravity/conversations/*.db"


def agy_resume_file(session_id: str, *, sessions=None) -> Path:
    path = AgyAdapter().find_session_file(session_id, sessions=sessions)
    if path is None:
        raise ValueError(strict_resume_error(session_id, "找不到 agy 会话 DB"))
    try:
        with path.open("rb") as handle:
            header = handle.read(100)
    except OSError as exc:
        raise ValueError(strict_resume_error(session_id, "agy 会话 DB 文件头不可读")) from exc
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00"):
        raise ValueError(strict_resume_error(session_id, "agy 会话 DB 文件头无效"))
    return path


class AgyAdapter(ProviderAdapter):
    protocol = "agy"
    needs_fresh_session_id = False
    uses_output_file = False
    appends_session_suffix = True
    persists_failed_session_id = False
    supports_auto_recovery = False
    requires_resume_file = True

    def build_headless_command(
        self,
        member: str,
        prompt: str,
        executable: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        spec: dict,
        task_kind: str | None = None,
        session: dict | None = None,
        add_dirs=None,
        allowed_tools=None,
        attach_paths=None,
        task_profile: str | None = None,
        difficulty: str | None = None,
        risk: str | None = None,
        long_context: bool = False,
        reasoning_insufficient: bool = False,
        same_hypothesis_failures: int = 0,
        sessions=None,
        expand_path_fn=None,
    ) -> tuple[list[str], dict]:
        kwargs = {}
        if expand_path_fn is not None:
            kwargs["expand_path_fn"] = expand_path_fn
        return build_cli_command_pipeline(
            self, member, prompt, executable, model, effort,
            spec=spec, task_kind=task_kind, session=session,
            add_dirs=add_dirs, allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            sessions=sessions, **kwargs,
        )

    def build_scope_flags(
        self,
        *,
        spec: dict,
        member: str,
        add_dirs: Sequence[str | Path] | None,
        allowed_tools: Sequence[str] | None,
        expand_path_fn=expand_path,
    ) -> list[str]:
        for name, values in (("add_dirs", add_dirs), ("allowed_tools", allowed_tools)):
            if values is not None and (
                isinstance(values, (str, bytes)) or not isinstance(values, Sequence)
            ):
                raise ValueError(f"{name} 必须是序列")
        if allowed_tools:
            raise ValueError(f"成员 {member} 不支持 allowed_tools")

        def validate(value: str, name: str) -> str:
            if (
                not value.strip()
                or value.lstrip().startswith("-")
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)
            ):
                raise ValueError(f"{name} 包含无效值: {value!r}")
            return value

        flags: list[str] = []
        seen: set[str] = set()
        for directory in add_dirs or ():
            if not isinstance(directory, (str, Path)):
                raise ValueError("add_dirs 必须包含字符串或 Path")
            raw = validate(str(directory), "add_dirs")
            expanded = validate(str(expand_path_fn(raw)), "add_dirs")
            if expanded in seen:
                continue
            seen.add(expanded)
            flags.extend(["--add-dir", expanded])
        return flags

    def uses_model_suffix_effort(self, spec: dict[str, Any]) -> bool:
        return (
            spec.get("member_id") in ("antigravity", "agy_worker")
            or (spec.get("session_binding") or {}).get("protocol") == "agy"
        )

    def adjust_effort_selection(
        self, *, spec, cli_cfg, selected, model_meta, flags,
        selected_model_id, model_explicit, norm_effort,
    ):
        if not model_explicit:
            if not model_meta.endswith("-" + selected):
                model_meta = next(m for m in cli_cfg["allowed_models"] if m.endswith("-" + selected))
                flags[-1] = model_meta
        elif norm_effort and not model_meta.endswith("-" + norm_effort):
            raise ValueError("模型后缀与思考等级不匹配")
        selected = model_meta.rsplit("-", 1)[-1]
        selected_model_id = model_meta
        return selected, model_meta, flags, selected_model_id

    def session_parts(self, *, session, spec, base_args, sessions=None):
        sessions_mod = sessions or base.sessions_module
        resume_id = session.get("resume_session_id")
        session_flags = ["--output-format", "json"]
        if resume_id is not None:
            sessions_mod.validate_session_id(resume_id, "resume_session_id")
            session_flags.extend(["--conversation", resume_id])
        return base_args, [], session_flags

    def update_command_prompt(
        self,
        command: list[str],
        *,
        executable: str | None = None,
        prompt: str | None = None,
    ) -> list[str]:
        if executable is not None and command:
            command[0] = executable
        if prompt is not None and command:
            if "--print" in command:
                index = command.index("--print") + 1
                if index < len(command):
                    command[index] = prompt
                    return command
            command[-1] = prompt
        return command

    def assemble_command(
        self, *, executable, base_args, flags, session_flags, prompt, session_protocol=None,
    ) -> list[str]:
        # agy --print takes the prompt as its value; keep flags after it.
        args = [executable] + list(base_args)
        if "--print" in args:
            index = args.index("--print") + 1
            return args[:index] + [prompt] + args[index:] + list(flags) + list(session_flags)
        return args + list(flags) + list(session_flags) + [prompt]

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        meta = meta or {}
        member_name = str(meta.get("member") or meta.get("worker") or "").strip()
        mode = str(meta.get("mode") or "").strip()
        if (
            member_name in ("agy_ro", "agy_worker", "agy_cli") and mode == "workspace-write"
        ) or (
            member_name == "agy_rw" and mode == "read-only"
        ):
            raise ValueError(
                f"AGY 交互接管成员与读写模式冲突，拒绝接管: member={member_name!r}, mode={mode!r}"
            )
        if member_name == "antigravity" and mode != "read-only":
            mode_args = ["--mode", "auto"]
        elif member_name == "agy_rw" or (not member_name and mode == "workspace-write"):
            mode_args = ["--mode", "auto", "--sandbox"]
        else:
            mode_args = ["--mode", "plan", "--sandbox"]
        args = [str(executable or "agy"), *mode_args]
        model = meta.get("model")
        effort = meta.get("effective_effort")
        has_model = isinstance(model, str) and bool(model)
        if has_model:
            args.extend(["--model", model])
        if isinstance(effort, str) and effort:
            if not (has_model and model.lower().endswith(f"-{effort.lower()}")):
                args.extend(["--effort", effort])
        if resume:
            base.sessions_module.validate_session_id(session_id)
            args.extend(["--resume", session_id])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

    def find_session_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        *,
        sessions=None,
    ) -> Path | None:
        (sessions or base.sessions_module).validate_session_id(session_id)
        # Only accept the canonical DB for this ID, never a stored path or a WAL/SHM sidecar.
        # Prefer standalone agy CLI dir, then fall back to desktop Antigravity dir.
        resolved_home = Path.home().resolve()
        candidates = (
            resolved_home / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.db",
            resolved_home / ".gemini" / "antigravity" / "conversations" / f"{session_id}.db",
        )
        for path in candidates:
            try:
                if path.resolve() == path and path.is_file():
                    return path
            except (OSError, RuntimeError):
                continue
        return None

    def find_resume_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        cwd: str | None = None,
        *,
        sessions=None,
    ) -> Path:
        return agy_resume_file(session_id, sessions=sessions)

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_agy_output(stdout_text)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        kind = str(obj.get("type") or obj.get("event") or "")
        status = obj.get("status")
        if isinstance(status, str) and status.lower() in ("error", "failed", "failure"):
            detail = obj.get("error") or obj.get("message") or obj.get("response") or status
            return base.extract_event_text(detail) or status
        text = base.extract_event_text(obj.get("response")) or base.extract_event_text(obj.get("message"))
        if isinstance(obj.get("content"), (str, list, dict)):
            text = text or base.extract_event_text(obj.get("content"))
        if text:
            return text
        if kind:
            return kind
        if isinstance(status, str) and status:
            return f"status:{status}"
        return None

def build_headless_command(*args, **kwargs):
    return AgyAdapter().build_headless_command(*args, **kwargs)
