"""Pi (gemini_pi) CLI protocol adapter."""

from __future__ import annotations

import json
import shlex
import time
from pathlib import Path
from typing import Any

from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
    squash_text,
    strict_resume_error,
)

PI_UNSUPPORTED_NATIVE_TOOL_ERRORS = frozenset({
    "UNSUPPORTED_NATIVE_TOOL_REPORT",
    "UNSUPPORTED_NATIVE_TOOL_EVENT",
})
PI_RECOVERABLE_ERRORS = frozenset({
    "NATIVE_CONNECTION_FAILED",
    "NATIVE_STREAM_RESET",
    "NATIVE_STREAM_CLOSED_EARLY",
    "NATIVE_FRAME_REJECTED",
}) | PI_UNSUPPORTED_NATIVE_TOOL_ERRORS
PI_CONTINUE_PROMPT = "上轮连接中断。请根据同一会话中的原任务和已有结果从断点继续，先核对进度，避免重复已完成的操作。"
PI_NATIVE_TOOL_CONTINUE_PROMPT = (
    "上一轮触发了不受支持的原生工具。请不要调用内置网页搜索或代码执行等原生工具，"
    "仅使用本地文件与 bash 工具，按同一会话中的原任务和已有结果继续完成当前任务。"
)


def pi_session_messages(path: Path) -> list[dict[str, Any]]:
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


def pi_message_text(message: dict[str, Any]) -> str:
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


def pi_message_has_tool_call(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "toolCall" for block in content
    )


def _find_pi_session_file(
    session_id: str,
    entry: dict[str, Any] | None = None,
    *,
    sessions=None,
) -> Path | None:
    return PiAdapter().find_session_file(session_id, entry, sessions=sessions)


def pi_resume_file(session_id: str, entry: dict[str, Any], cwd: str, *, sessions=None) -> Path:
    path = _find_pi_session_file(session_id, entry, sessions=sessions)
    if path is None:
        raise ValueError(strict_resume_error(session_id, "找不到 Pi 会话文件"))
    # Pi can initialize an empty file even when using --session with a path.
    try:
        with path.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline(65536))
    except (OSError, ValueError) as exc:
        raise ValueError(strict_resume_error(session_id, "Pi 会话文件头不可读")) from exc
    if not isinstance(header, dict) or header.get("type") != "session" or header.get("id") != session_id:
        raise ValueError(strict_resume_error(session_id, "Pi 会话文件头的 session_id 不匹配"))
    source_cwd = header.get("cwd")
    if source_cwd is not None and (
        not isinstance(source_cwd, str) or Path(source_cwd).resolve() != Path(cwd).resolve()
    ):
        raise ValueError(strict_resume_error(session_id, f"Pi 会话文件的 cwd 不匹配: {source_cwd}"))
    return path


def pi_recovery_code(error: str | None) -> str | None:
    if not error:
        return None
    code = error.strip().removeprefix("Native response failed verification: ")
    if code.startswith("[") and code.endswith("]"):
        code = code[1:-1]
    return code if code in PI_RECOVERABLE_ERRORS else None


def pi_recovery_prompt(code: str) -> str:
    if code in PI_UNSUPPORTED_NATIVE_TOOL_ERRORS:
        return PI_NATIVE_TOOL_CONTINUE_PROMPT
    return PI_CONTINUE_PROMPT


class PiAdapter(ProviderAdapter):
    protocol = "pi"
    session_glob_pattern = ".pi/agent/sessions/*/*_{session_id}.jsonl"
    needs_fresh_session_id = True
    uses_output_file = False
    appends_session_suffix = True
    persists_failed_session_id = True
    supports_auto_recovery = True
    requires_resume_file = True
    uses_parsed_context_tokens = True
    uses_pi_session_key = True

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

    def session_parts(self, *, session, spec, base_args, sessions=None):
        sessions_mod = sessions or base.sessions_module
        resume_id = session.get("resume_session_id")
        session_id = resume_id if resume_id is not None else session.get("new_session_id")
        if session_id is None:
            raise ValueError("pi 会话绑定缺少 new_session_id")
        sessions_mod.validate_session_id(
            session_id,
            "resume_session_id" if resume_id is not None else "new_session_id",
        )
        resume_file = session.get("resume_file")
        # --session-id will create an empty session when the ID is missing.
        session_flags = ["--mode", "json", "--print"]
        session_flags.extend(["--session", resume_file] if resume_file else ["--session-id", session_id])
        return base_args, [], session_flags

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        if not executable:
            raise ValueError("未找到 pi 可执行文件，无法打开交互式终端")
        model = meta.get("model")
        effort = meta.get("effective_effort")
        args = [str(executable), "--approve"]
        args.extend(["--session", str(resume_file)] if resume_file else ["--session-id", session_id])
        if isinstance(model, str) and model and model != "gemini-flash":
            args.extend(["--provider", "gemini-app", "--model", model])
        if isinstance(effort, str) and effort and model != "gemini-flash":
            args.extend(["--thinking", effort])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

    def find_session_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        *,
        sessions=None,
    ) -> Path | None:
        (sessions or base.sessions_module).validate_session_id(session_id)
        matches = []
        for path in self._session_candidates(session_id, entry):
            if not path.name.endswith(f"_{session_id}.jsonl"):
                continue
            try:
                if path.is_file():
                    matches.append(path.resolve())
            except OSError:
                continue
        if len(set(matches)) > 1:
            raise ValueError(strict_resume_error(session_id, "找到多个 Pi 会话文件"))
        return matches[0] if matches else None

    def find_resume_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        cwd: str | None = None,
        *,
        sessions=None,
    ) -> Path:
        return pi_resume_file(
            session_id, entry or {}, cwd if cwd is not None else ".", sessions=sessions,
        )

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_pi_output(stdout_text)

    def extract_session_id(self, obj: dict[str, Any], *, sessions: Any = None) -> str | None:
        return base.extract_session_id(obj, allow_session_type_id=True, sessions=sessions)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        kind = str(obj.get("type") or "")
        if kind == "session":
            return "session started"
        if kind in ("message_update", "message_start", "message_end", "turn_end", "message"):
            message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            text = base.extract_event_text(message)
            if kind == "message_end":
                stop_reason = message.get("stopReason")
                if stop_reason in ("error", "aborted"):
                    detail = message.get("errorMessage") or stop_reason
                    return f"message {stop_reason}: {detail}"
            if text:
                return text
            if isinstance(message, dict) and message.get("role"):
                return f"message {message.get('role')}"
        if kind in ("tool_execution_start", "tool_execution_end", "tool_call"):
            name = obj.get("toolName") or obj.get("tool_name") or obj.get("name")
            if isinstance(name, str) and name:
                args = obj.get("args")
                if isinstance(args, str) and args.strip():
                    return f"tool:{name} {args.strip()}"
                return f"tool:{name}"
        if kind == "agent_end":
            messages = obj.get("messages")
            if isinstance(messages, list):
                for item in reversed(messages):
                    if isinstance(item, dict) and item.get("role") == "assistant":
                        text = base.extract_event_text(item)
                        if text:
                            return text
            return "agent_end"
        if kind in ("error", "auto_retry_start"):
            return base.extract_event_text(obj.get("error")) or base.extract_event_text(obj) or kind
        text = base.extract_event_text(obj)
        if text:
            return text
        if kind and kind not in ("message_update",):
            return kind
        return None

    def parse_timeout_output(self, stdout, *, output_file=None, sessions=None):
        if not isinstance(stdout, str):
            return {}
        return self.parse_headless_output(
            stdout, output_file=output_file, sessions=sessions,
        )

def build_headless_command(*args, **kwargs):
    return PiAdapter().build_headless_command(*args, **kwargs)
