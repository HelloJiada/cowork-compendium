"""Grok CLI (grok) protocol adapter."""

from __future__ import annotations

import shlex
from typing import Any

from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
)


class GrokAdapter(ProviderAdapter):
    protocol = "grok"
    session_glob_pattern = (
        ".grok/agent-host/projects/*/agent-transcripts/{session_id}/{session_id}.jsonl"
    )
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

    def session_parts(self, *, session, spec, base_args, sessions=None):
        sessions_mod = sessions or base.sessions_module
        resume_id = session.get("resume_session_id")
        session_flags = ["--output-format", "stream-json"]
        if resume_id:
            sessions_mod.validate_session_id(resume_id, "resume_session_id")
            session_flags = ["--resume", resume_id] + session_flags
        return base_args, [], session_flags

    def assemble_command(
        self, *, executable, base_args, flags, session_flags, prompt, session_protocol=None,
    ) -> list[str]:
        non_p_base_args: list[str] = []
        for token in base_args:
            if token == "-p":
                continue
            non_p_base_args.append(token)

        def strip_output_format(values: list[str]) -> list[str]:
            cleaned: list[str] = []
            index = 0
            while index < len(values):
                flag = values[index]
                if flag == "--output-format":
                    index += 2
                    continue
                if flag.startswith("--output-format="):
                    index += 1
                    continue
                cleaned.append(flag)
                index += 1
            return cleaned

        final_flags = strip_output_format(list(flags))
        final_session_flags = strip_output_format(list(session_flags))
        final_session_flags.extend(["--output-format", "stream-json"])
        return [
            executable,
            *non_p_base_args,
            *final_flags,
            *final_session_flags,
            "-p",
            prompt,
        ]

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_grok_output(stdout_text)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        return base.summarize_stream_json_event(obj)

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        args = [str(executable or "grok")]
        meta = meta or {}
        member = str(meta.get("member") or "").strip()
        mode = str(meta.get("mode") or "").strip()
        if (
            member in ("grok_ro", "grok") and mode == "workspace-write"
        ) or (
            member == "grok_rw" and mode == "read-only"
        ):
            raise ValueError(
                f"Grok 交互接管成员与读写模式冲突，拒绝接管: member={member!r}, mode={mode!r}"
            )
        if member == "grok_rw" or (not member and mode == "workspace-write"):
            args.extend([
                "--sandbox", "workspace",
                "--permission-mode", "bypassPermissions",
                "--no-memory",
            ])
        else:
            args.extend([
                "--sandbox", "read-only",
                "--permission-mode", "dontAsk",
                "--disallowed-tools", "StrReplace,Delete,EditNotebook",
                "--no-memory",
            ])
        if resume:
            base.sessions_module.validate_session_id(session_id)
            args.extend(["--resume", session_id])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

def build_headless_command(*args, **kwargs):
    return GrokAdapter().build_headless_command(*args, **kwargs)
