"""Antigravity (agy --print) CLI protocol adapter."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
    strict_resume_error,
)

AGY_SESSION_DB_PATTERN = ".gemini/antigravity/conversations/*.db"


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

    def uses_model_suffix_effort(self, spec: dict[str, Any]) -> bool:
        return spec.get("member_id") == "antigravity"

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
        args = [str(executable or "agy"), "--mode", "auto"]
        model = meta.get("model")
        effort = meta.get("effective_effort")
        if isinstance(model, str) and model:
            args.extend(["--model", model])
        if isinstance(effort, str) and effort:
            args.extend(["--effort", effort])
        if resume:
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
        home = Path.home()
        root = home.resolve() / ".gemini" / "antigravity" / "conversations"
        path = root / f"{session_id}.db"
        try:
            return path if path.resolve() == path and path.is_file() else None
        except (OSError, RuntimeError):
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

def build_headless_command(*args, **kwargs):
    return AgyAdapter().build_headless_command(*args, **kwargs)
