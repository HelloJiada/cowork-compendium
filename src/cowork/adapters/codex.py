"""Codex CLI protocol adapter."""

from __future__ import annotations

import re
import shlex

from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
)


def codex_progress(stderr: str, prompt: str) -> str:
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


def transport_summary(stderr: str) -> str:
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


def format_timeout_message(
    member: str,
    timeout_sec: int | None,
    stderr: str,
    prompt: str,
    *,
    transport_debug: bool = False,
    transport_summary_fn=None,
) -> str:
    message = f"[ERROR] {member} 执行超时（>{timeout_sec}s）"
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    if transport_debug:
        summary_fn = transport_summary_fn or transport_summary
        return message + "\n" + summary_fn(stderr)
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
    return message + "；末段日志：" + codex_progress(stderr, prompt)


class CodexAdapter(ProviderAdapter):
    protocol = "codex"
    session_glob_pattern = ".codex/sessions/**/*{session_id}*.jsonl"
    needs_fresh_session_id = False
    uses_output_file = True
    appends_session_suffix = False
    persists_failed_session_id = False
    supports_auto_recovery = False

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
        output_file = session.get("output_file")
        if (
            not isinstance(output_file, str)
            or not output_file.strip()
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in output_file)
        ):
            raise ValueError("codex 会话绑定缺少合法 output_file")
        resume_id = session.get("resume_session_id")
        extra_flags: list[str] = []
        if resume_id is not None:
            sessions_mod.validate_session_id(resume_id, "resume_session_id")
            args = list(base_args)
            removed_sandbox = None
            while "--sandbox" in args:
                idx = args.index("--sandbox")
                if idx + 1 < len(args):
                    removed_sandbox = args[idx + 1]
                    args = args[:idx] + args[idx + 2:]
                else:
                    args = args[:idx]
            if removed_sandbox is None and isinstance(spec, dict):
                spec_base = list(spec.get("base_args") or ())
                if "--sandbox" in spec_base:
                    s_idx = spec_base.index("--sandbox")
                    if s_idx + 1 < len(spec_base):
                        removed_sandbox = spec_base[s_idx + 1]
            if len(args) >= 2 and args[0] == "exec" and args[1] == "resume":
                base_args = args
            elif args and args[0] == "exec":
                base_args = ["exec", "resume"] + args[1:]
            elif args and args[0] == "resume":
                base_args = ["exec"] + args
            else:
                base_args = ["exec", "resume"] + args
            if removed_sandbox:
                extra_flags.extend(["-c", f'sandbox_mode="{removed_sandbox}"'])
            session_flags = ["--json", "-o", output_file, resume_id]
        else:
            session_flags = ["--json", "-o", output_file]
        return base_args, extra_flags, session_flags

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        meta = meta or {}
        member = str(meta.get("member") or meta.get("worker") or "").strip()
        mode = str(meta.get("mode") or "").strip()
        if (member == "codex_ro" and mode == "workspace-write") or (
            member == "codex_rw" and mode == "read-only"
        ):
            raise ValueError(
                f"Codex 交互接管成员与读写模式冲突，拒绝接管: member={member!r}, mode={mode!r}"
            )
        args = [str(executable or "codex")]
        if member == "codex_rw" or (not member and mode == "workspace-write"):
            args.extend(["-s", "workspace-write"])
        else:
            args.extend(["-s", "read-only"])
        model = meta.get("model")
        effort = meta.get("effective_effort")
        if isinstance(model, str) and model:
            args.extend(["-m", model])
        if isinstance(effort, str) and effort:
            args.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if resume:
            base.sessions_module.validate_session_id(session_id)
            args.extend(["resume", session_id])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_codex_output(stdout_text, output_file)

    def summarize_event(self, obj: dict) -> str | None:
        kind = str(obj.get("type") or "")
        item = obj.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "")
            text = base.extract_event_text(item)
            if text:
                if item_type in ("command_execution", "command"):
                    command = item.get("command")
                    if isinstance(command, str) and command.strip() and command.strip() not in text:
                        return f"$ {command.strip()} :: {text}"
                    if isinstance(command, list) and command:
                        return f"$ {' '.join(str(x) for x in command)} :: {text}"
                return text
            if item_type:
                return f"item:{item_type}"
        if kind == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if usage:
                return (
                    "turn.completed usage "
                    f"in={usage.get('input_tokens', 0)} "
                    f"cached={usage.get('cached_input_tokens', 0)} "
                    f"out={usage.get('output_tokens', 0)}"
                )
            return "turn.completed"
        if kind in ("turn.started", "thread.started"):
            return kind.replace(".", " ")
        if kind == "error":
            return base.extract_event_text(obj.get("error")) or base.extract_event_text(obj.get("message")) or "error"
        if kind == "event_msg":
            payload = obj.get("payload")
            if isinstance(payload, dict):
                ptype = str(payload.get("type") or "")
                if ptype == "token_count":
                    return "token_count"
                text = base.extract_event_text(payload)
                if text:
                    return text
                if ptype:
                    return f"event:{ptype}"
        for key in ("text", "message", "error", "delta"):
            text = base.extract_event_text(obj.get(key))
            if text:
                return text
        return None

def build_headless_command(*args, **kwargs):
    return CodexAdapter().build_headless_command(*args, **kwargs)
