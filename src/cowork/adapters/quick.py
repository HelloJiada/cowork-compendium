"""AWS Quick (quick protocol) CLI adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from ..config import expand_path
from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
)

_QUICK_MODE_MAP = {
    "quick-fast": "fast",
    "quick-balanced": "balanced",
    "quick-smart": "smart",
}


class QuickAdapter(ProviderAdapter):
    protocol = "quick"
    needs_fresh_session_id = False
    uses_output_file = False
    appends_session_suffix = True
    persists_failed_session_id = False
    supports_auto_recovery = False
    requires_resume_file = False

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
        kwargs: dict[str, Any] = {}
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

    def build_attach_flags(
        self,
        *,
        attach_paths=None,
        expand_path_fn=None,
    ) -> list[str]:
        if attach_paths is None:
            return []
        if isinstance(attach_paths, (str, bytes)) or not isinstance(attach_paths, Sequence):
            raise ValueError("attach_paths 必须是路径序列")
        expand = expand_path_fn or expand_path
        flags: list[str] = []
        for item in attach_paths:
            if not isinstance(item, (str, Path)):
                raise ValueError("attach_paths 必须包含字符串或 Path")
            raw = str(item)
            if (
                not raw.strip()
                or raw.lstrip().startswith("-")
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in raw)
            ):
                raise ValueError(f"attach_paths 包含无效路径: {item!r}")
            expanded = str(expand(raw))
            if (
                not expanded.strip()
                or expanded.lstrip().startswith("-")
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in expanded)
            ):
                raise ValueError(f"attach_paths 包含无效路径: {item!r}")
            flags.extend(["--attach", expanded])
        return flags

    def session_parts(self, *, session, spec, base_args, sessions=None):
        sessions_mod = sessions or base.sessions_module
        resume_id = session.get("resume_session_id")
        session_flags = ["--json"]
        if resume_id:
            sessions_mod.validate_session_id(resume_id, "resume_session_id")
            session_flags.extend(["--conversation-id", resume_id])
        return base_args, [], session_flags

    def assemble_command(
        self, *, executable, base_args, flags, session_flags, prompt, session_protocol=None,
    ) -> list[str]:
        mapped_flags: list[str] = []
        index = 0
        while index < len(flags):
            flag = flags[index]
            if (
                flag == "--mode"
                and index + 1 < len(flags)
                and flags[index + 1] in _QUICK_MODE_MAP
            ):
                mapped_flags.extend([flag, _QUICK_MODE_MAP[flags[index + 1]]])
                index += 2
                continue
            mapped_flags.append(flag)
            index += 1
        seen_json = False
        final_flags: list[str] = []
        for flag in mapped_flags:
            if flag == "--json":
                if seen_json:
                    continue
                seen_json = True
            final_flags.append(flag)
        final_session_flags: list[str] = []
        for flag in session_flags:
            if flag == "--json":
                if seen_json:
                    continue
                seen_json = True
            final_session_flags.append(flag)
        if not seen_json:
            final_session_flags.append("--json")
        return [
            executable,
            *base_args,
            *final_flags,
            *final_session_flags,
            prompt,
        ]

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_quick_output(stdout_text)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        status = obj.get("status")
        status_text = status.strip() if isinstance(status, str) and status.strip() else ""
        if obj.get("ok") is True and status == "ok":
            return base.extract_event_text(obj.get("text")) or "status:ok"
        detail = obj.get("error") or obj.get("message")
        detail_text = detail.strip() if isinstance(detail, str) and detail.strip() else ""
        if status_text and detail_text:
            return f"{status_text}: {detail_text}"
        if detail_text:
            return detail_text
        if status_text:
            return f"status:{status_text}"
        return base.extract_event_text(obj.get("text")) or None

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        raise ValueError(
            "AWS Quick（quick）仅支持原生非交互流（terminal=False），不支持交互式终端"
        )

    def find_session_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        *,
        sessions=None,
    ) -> Path | None:
        return None

    def find_resume_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        cwd: str | None = None,
        *,
        sessions=None,
    ) -> Path:
        raise ValueError("quick 协议通过远端 conversation_id 续接，无需本地会话文件")

def build_headless_command(*args, **kwargs):
    return QuickAdapter().build_headless_command(*args, **kwargs)
