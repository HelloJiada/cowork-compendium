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
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Sequence

from .config import DEEPSEEK_PATCH_DIR, ROOT, STATE_DIR, expand_path, load_team, resolve_active_pm, resolve_member_id
from .gate import _check_role, check_dispatch, check_role, evidence, get_kinds, nonempty
from .taxonomy import (
    EFFORT_ORDER,
    TaskKind,
    effort_rank,
    resolve_effort_with_clamp,
    validate_model_capability,
    validate_prompt_budget,
)
from . import budget, monitor, quota, sessions, terminal as terminal_io
terminal = terminal_io
from .adapters import (
    base as adapter_base,
    agy as agy_adapter,
    claude as claude_adapter,
    codex as codex_adapter,
    deepseek as deepseek_adapter,
    pi as pi_adapter,
    quick as quick_adapter,
    get_adapter,
)

logger = logging.getLogger("cowork.dispatch")

_REAL_SUBPROCESS_RUN = subprocess.run

DEFAULT_CWD = str(ROOT)
DEFAULT_MAX_RETURN_CHARS = 1500
DEFAULT_CONTEXT_MAX_CHARS = 12000
WRITE_MEMBERS = frozenset({"claude", "claude_adb", "codex_rw", "deepseek_rw", "agy_rw", "grok_rw", "doubao_rw", "codebuddy_rw"})
READ_ONLY_MEMBERS = frozenset({"codex_ro", "deepseek", "deepseek_ro", "agy_ro", "grok_ro", "doubao_ro", "codebuddy_ro"})
READ_ONLY_KINDS = frozenset({TaskKind.DOC_REVIEW.value, TaskKind.SECOND_OPINION.value})
DEEPSEEK_CHANNELS = frozenset({"deepseek_ro", "deepseek_rw"})
_DEEPSEEK_CHANNEL_MODES = {"deepseek_ro": "read-only", "deepseek_rw": "workspace-write"}
_DEEPSEEK_WRITE_TASK_KINDS_FALLBACK = frozenset({TaskKind.CODE.value, TaskKind.SCRIPT.value})
_PI_UNSUPPORTED_NATIVE_TOOL_ERRORS = pi_adapter.PI_UNSUPPORTED_NATIVE_TOOL_ERRORS
_PI_RECOVERABLE_ERRORS = pi_adapter.PI_RECOVERABLE_ERRORS
_PI_CONTINUE_PROMPT = pi_adapter.PI_CONTINUE_PROMPT
_PI_NATIVE_TOOL_CONTINUE_PROMPT = pi_adapter.PI_NATIVE_TOOL_CONTINUE_PROMPT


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
    raw_data = load_team() if team is None else team
    data = quota.apply_member_modes(raw_data)
    specs: dict[str, dict[str, Any]] = {}
    for ident, member in data["members"].items():
        cli_cfg = member.get("cli")
        if not isinstance(cli_cfg, dict):
            continue
        if ident == "deepseek":
            continue
        active_mode = member.get("_active_member_mode")
        mode_extra = {"member_mode": str(active_mode)} if active_mode else {}
        exe = expand_path(cli_cfg.get("default_path")) or cli_cfg["executable"]
        variants = cli_cfg.get("variants") or {}
        if "base_args" in cli_cfg:
            specs[ident] = {
                "member_id": ident,
                "executable": cli_cfg["executable"],
                "default_path": exe,
                "base_args": list(cli_cfg["base_args"]),
                "cli_cfg": cli_cfg,
                **mode_extra,
            }
        for variant_name, variant_args in variants.items():
            specs[variant_name] = {
                "member_id": ident,
                "executable": cli_cfg["executable"],
                "default_path": exe,
                "base_args": list(variant_args),
                "cli_cfg": cli_cfg,
                **mode_extra,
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


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _run_command(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_sec: int | float | None,
    terminal: bool = False,
    terminal_label: str = "worker",
    input_text: str | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
    on_process_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess:
    """Run a CLI command in its own process group and clean up the whole tree on timeout."""
    del terminal, terminal_label
    if on_stdout_line is not None:
        if subprocess.run is _REAL_SUBPROCESS_RUN:
            return _run_streaming_command(
                command,
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                input_text=input_text,
                on_stdout_line=on_stdout_line,
                on_process_start=on_process_start,
            )
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "capture_output": True,
            "text": True,
        }
        if input_text is not None:
            kwargs["input"] = input_text
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        if timeout_sec is not None:
            kwargs["timeout"] = timeout_sec
        res = subprocess.run(command, **kwargs)
        stdout = res.stdout
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        for raw_line in (stdout or "").splitlines():
            try:
                on_stdout_line(raw_line)
            except Exception as exc:
                logger.warning("on_stdout_line replay callback failed: %s", exc)
        return res
    if timeout_sec is None:
        kwargs = {
            "cwd": cwd,
            "env": env,
            "capture_output": True,
            "text": True,
        }
        if input_text is not None:
            kwargs["input"] = input_text
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        return subprocess.run(command, **kwargs)
    if input_text is not None:
        return _run_streaming_command(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            input_text=input_text,
            on_stdout_line=None,
            on_process_start=on_process_start,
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
    if on_process_start is not None and isinstance(proc.pid, int) and proc.pid > 0:
        try:
            on_process_start(proc.pid)
        except Exception as exc:
            logger.warning("on_process_start callback failed: %s", exc)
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


def _run_streaming_command(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_sec: int | float | None,
    input_text: str | None,
    on_stdout_line: Callable[[str], None] | None,
    on_process_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess:
    """Run with real-time line callbacks while draining both pipes and killing the group on timeout."""
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if on_process_start is not None and isinstance(proc.pid, int) and proc.pid > 0:
        try:
            on_process_start(proc.pid)
        except Exception as exc:
            logger.warning("on_process_start callback failed: %s", exc)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _read_stream(stream, chunks: list[str], callback: Callable[[str], None] | None) -> None:
        try:
            for raw in iter(stream.readline, ""):
                chunks.append(raw)
                if callback is not None:
                    line = raw.rstrip("\r\n")
                    try:
                        callback(line)
                    except Exception as exc:
                        logger.warning("on_stdout_line callback failed: %s", exc)
        except (OSError, ValueError) as exc:
            logger.debug("stream reader stopped: %s", exc)
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _write_stdin() -> None:
        try:
            if proc.stdin is not None and input_text is not None:
                proc.stdin.write(input_text)
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass

    out_thread = threading.Thread(
        target=_read_stream,
        args=(proc.stdout, stdout_chunks, on_stdout_line),
        daemon=True,
    )
    err_thread = threading.Thread(
        target=_read_stream,
        args=(proc.stderr, stderr_chunks, None),
        daemon=True,
    )
    in_thread = (
        threading.Thread(target=_write_stdin, daemon=True)
        if input_text is not None else None
    )
    out_thread.start()
    err_thread.start()
    if in_thread is not None:
        in_thread.start()
    timed_out = False
    try:
        if timeout_sec is None:
            proc.wait()
        else:
            proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        _signal_process_group(proc, signal.SIGTERM)
        grace_deadline = time.monotonic() + 0.5
        while time.monotonic() < grace_deadline:
            leader_exited = proc.poll() is not None
            readers_alive = out_thread.is_alive() or err_thread.is_alive()
            group_alive = _process_group_alive(proc.pid)
            if leader_exited and not readers_alive and not group_alive:
                break
            time.sleep(0.05)
        leader_exited = proc.poll() is not None
        readers_alive = out_thread.is_alive() or err_thread.is_alive()
        group_alive = _process_group_alive(proc.pid)
        if not (leader_exited and not readers_alive and not group_alive):
            _signal_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            out_thread.join(timeout=2)
            err_thread.join(timeout=2)
    finally:
        if in_thread is not None:
            in_thread.join(timeout=2)
        out_thread.join(timeout=5)
        err_thread.join(timeout=5)
        for stream, thread in ((proc.stdout, out_thread), (proc.stderr, err_thread)):
            if thread.is_alive() and stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
    stdout = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks)
    if timed_out:
        raise subprocess.TimeoutExpired(
            command,
            timeout_sec,
            output=stdout,
            stderr=stderr,
        )
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _deepseek_spec(team: dict[str, Any] | None = None) -> dict[str, Any]:
    data = load_team() if team is None else team
    return deepseek_adapter.deepseek_spec(data)


def _deepseek_channel_permission_mode(channel: str, team: dict[str, Any] | None = None) -> str:
    if channel not in _DEEPSEEK_CHANNEL_MODES:
        raise ValueError(f"不支持的 DeepSeek 通道: {channel!r}")
    data = load_team() if team is None else team
    return deepseek_adapter.deepseek_channel_permission_mode(channel, data)


def _deepseek_write_task_kinds(team: dict[str, Any]) -> frozenset[str]:
    return deepseek_adapter.deepseek_write_task_kinds(team)


def subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    extra_paths = [
        os.path.expanduser("~/.local/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ]
    existing = [p for p in env.get("PATH", "").split(":") if p]
    ordered: list[str] = []
    for p in (*extra_paths, *existing):
        if p and p not in ordered:
            ordered.append(p)
    env["PATH"] = ":".join(ordered)
    return env


def _is_agy_ide_shim(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    if not head.startswith(b"#!"):
        return False
    text = head.decode("utf-8", errors="ignore")
    return (
        "open -a Antigravity" in text
        or 'open -a "Antigravity' in text
        or "open -a 'Antigravity" in text
        or "ELECTRON_RUN_AS_NODE=1" in text
        or 'ELECTRON_RUN_AS_NODE="1"' in text
        or "ELECTRON_RUN_AS_NODE='1'" in text
    )


def resolve_bin(name: str, env_override: str | None = None, default_path: str | None = None) -> str | None:
    if env_override and os.environ.get(env_override):
        candidate = os.environ[env_override]
        if os.path.exists(candidate):
            return candidate
    expanded = expand_path(default_path)
    if expanded and os.path.isfile(expanded) and os.access(expanded, os.X_OK):
        if not (name == "agy" and _is_agy_ide_shim(expanded)):
            return expanded
    search_path = subprocess_env()["PATH"]
    if name == "agy":
        seen: set[str] = set()
        for folder in search_path.split(os.pathsep):
            if not folder or folder in seen:
                continue
            seen.add(folder)
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                if not _is_agy_ide_shim(candidate):
                    return candidate
        return None
    return shutil.which(name, path=search_path)



def _attempt_role(
    member: str | None,
    *,
    task_kind: str | None = None,
    source: str | None = None,
) -> str:
    if (
        member in ("codex_ro", "deepseek_ro", "agy_ro")
        or task_kind in ("doc_review", "second_opinion")
        or source in ("dispatch_deepseek", "codex_review")
    ):
        return "reviewer"
    return "author"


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
    role: str | None = None,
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
        role=role,
    )


def _budget_finish(
    attempt_id: str | None,
    *,
    outcome: str,
    output: str = "",
    duration_ms: float | None = None,
    usage: dict[str, Any] | None = None,
    error: str | None = None,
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


def _monitor_call(action: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return action(*args, **kwargs)
    except Exception as exc:
        logger.warning("monitor %s failed: %s", getattr(action, "__name__", action), exc)
        return None


def _stream_monitor_handler(
    attempt_id: str,
    protocol: str | None,
    discovered: dict[str, str | None],
    *,
    on_stdout_line: Callable[[str], None] | None = None,
) -> Callable[[str], None]:
    def handle(line: str) -> None:
        if on_stdout_line is not None:
            try:
                on_stdout_line(line)
            except Exception as exc:
                logger.warning("on_stdout_line forwarding failed: %s", exc)
        if not protocol:
            return
        summary, session_id = monitor.summarize_stream_line(protocol, line)
        if session_id:
            discovered["session_id"] = session_id
        if summary:
            _monitor_call(
                monitor.record_run_progress,
                attempt_id,
                summary=summary,
                session_id=session_id or discovered.get("session_id"),
            )
    return handle


def _check_terminal_policy(team: dict[str, Any], member: str, terminal: bool) -> None:
    del team, member
    if not isinstance(terminal, bool):
        raise ValueError("terminal 必须为布尔值")
    if terminal:
        raise ValueError(
            "旧交互式终端自动打字派单模式已移除；请默认使用原生无头派单（terminal=False），"
            "需人工插手时执行 python3 -B manage.py resume --task-id <任务编号> 或在胶囊点「接管 ↗」"
        )


def _adapter_for_cli_spec(spec: dict[str, Any]) -> Any:
    protocol = sessions.protocol_for(spec)
    if protocol is None:
        protocol = {
            "codex": "codex",
            "claude": "claude",
            "gemini_pi": "pi",
            "antigravity": "agy",
            "agy_worker": "agy",
            "aws_quick": "quick",
            "grok": "grok",
            "doubao": "doubao",
            "codebuddy": "codebuddy",
        }.get(spec.get("member_id") or "")
    if protocol is None:
        raise ValueError(f"不支持的成员协议: {spec.get('member_id')!r}")
    return get_adapter(protocol)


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
    attach_paths: Sequence[str | Path] | None = None,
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
    adapter = _adapter_for_cli_spec(spec)
    command, meta = adapter.build_headless_command(
        member, prompt, executable, model, effort,
        spec=spec, task_kind=task_kind, session=session,
        add_dirs=add_dirs, allowed_tools=allowed_tools,
        attach_paths=attach_paths,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        sessions=sessions, expand_path_fn=expand_path,
    )
    if spec.get("member_mode"):
        meta["member_mode"] = str(spec["member_mode"])
    return command, meta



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
) -> tuple[list[str], dict[str, str]]:
    data_team = team if team is not None else load_team()
    return deepseek_adapter.build_deepseek_command(
        executable, effort, task_kind=task_kind, patch_dir=patch_dir, team=data_team,
        permission_mode=permission_mode, main_cli=main_cli,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )



def _deepseek_headless_command(executable: str, meta: dict[str, Any]) -> list[str]:
    return deepseek_adapter.deepseek_headless_command(executable, meta)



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
    if canonical == active_pm == "gemini_pi":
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




def _transport_summary(stderr: str) -> str:
    return codex_adapter.transport_summary(stderr)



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
    attach_paths: Sequence[str | Path] | None = None,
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
    if attach_paths is not None:
        if isinstance(attach_paths, (str, bytes)) or not isinstance(attach_paths, Sequence):
            raise ValueError("attach_paths 必须是路径序列")
        if len(attach_paths) > 0:
            raise ValueError("成员协议 'deepseek' 不支持 attach_paths 附件上传")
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
        permission_mode=mode, main_cli=entry,
    )
    if model is not None:
        raise ValueError(f"成员 {member} 的模型已固定，不允许动态指定 model，请使用 task_profile")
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
    attach_paths: Sequence[str | Path] | None = None,
    allow_self_cli: bool = False,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    _entry: str | None = None,
    terminal: bool = False,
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
    team = quota.apply_member_modes(load_team())
    _check_terminal_policy(team, member, terminal)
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
            attach_paths=attach_paths,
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
    if specs[member]["member_id"] == resolve_active_pm(team, main_cli=entry, required=False):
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
    if terminal and sessions.protocol_for(specs[member]) == "quick":
        raise ValueError(
            "AWS Quick（quick）仅支持原生非交互流（terminal=False），不支持交互式终端"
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
        attach_paths=attach_paths,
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
    if specs[member]["member_id"] == "gemini_pi" and sessions.normalize_task_id(task_id) is None:
        raise ValueError(
            "Gemini Pi派单必须传 task_id（同一任务续调用同一 task_id；新任务换新 task_id，默认新建会话）"
        )
    return team, specs, command, meta


def _strict_resume_error(session_id: str, reason: str) -> str:
    return f"任务会话 {session_id} 续接失败：{reason}；如需另起，请传 fresh_session=True"


def _pi_recovery_code(error: str | None) -> str | None:
    return pi_adapter.pi_recovery_code(error)



def _pi_recovery_prompt(code: str) -> str:
    return pi_adapter.pi_recovery_prompt(code)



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
    attach_paths: Sequence[str | Path] | None = None,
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
    reviewer: str | None = None,
    attempt_id: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    monitor_attempt = attempt_id or f"local-{uuid.uuid4().hex[:12]}"
    started = time.perf_counter()
    try:
        normalized_task = sessions.normalize_task_id(task_id)
    except ValueError:
        normalized_task = task_id
    discovered: dict[str, str | None] = {"session_id": None}
    role = _attempt_role(member, task_kind=task_kind, source="dispatch_cli_bound")
    _monitor_call(
        monitor.record_run_start,
        monitor_attempt,
        task_id=normalized_task,
        member=member,
        worker=spec.get("member_id") or member,
        role=role,
        model=meta.get("model"),
        effort=meta.get("effective_effort"),
        mode=sessions.worker_mode(member, spec),
        cwd=cwd,
        pid=os.getpid(),
    )
    handler = _stream_monitor_handler(
        monitor_attempt, protocol, discovered,
    )
    def _record_bound_pid(child_pid: int) -> None:
        _monitor_call(monitor.record_run_pid, monitor_attempt, child_pid)
    try:
        result, dispatch_usage = _dispatch_bound_cli_impl(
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
            attach_paths=attach_paths,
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
            reviewer=reviewer,
            on_stdout_line=handler,
            on_process_start=_record_bound_pid,
        )
    except BaseException as exc:
        _monitor_call(
            monitor.record_run_end,
            monitor_attempt,
            outcome="error",
            duration_ms=(time.perf_counter() - started) * 1000,
            session_id=discovered.get("session_id"),
            error=repr(exc)[:500],
        )
        raise
    session_id = discovered.get("session_id")
    if session_id is None and normalized_task is not None:
        try:
            rows = sessions.list_task_sessions(task_id=normalized_task, worker=member)
            if rows:
                session_id = rows[0].get("session_id")
        except (ValueError, OSError):
            pass
    outcome = _outcome_from_text(result)
    error = None
    if outcome != "ok" and isinstance(result, str):
        error = result[:500]
    _monitor_call(
        monitor.record_run_end,
        monitor_attempt,
        outcome=outcome,
        duration_ms=(time.perf_counter() - started) * 1000,
        session_id=session_id,
        usage=dispatch_usage,
        error=error,
    )
    return result, dispatch_usage


def _dispatch_bound_cli_impl(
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
    attach_paths: Sequence[str | Path] | None = None,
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
    reviewer: str | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
    on_process_start: Callable[[int], None] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    normalized_task_id = sessions.normalize_task_id(task_id)
    if not isinstance(fresh_session, bool):
        raise ValueError("fresh_session 必须为布尔值")
    key, scope = sessions.binding_scope(main_identity, member, spec, cwd) if main_identity else (None, {})
    mode = sessions.worker_mode(member, spec)
    worker_member = spec.get("member_id") or member
    try:
        adapter = get_adapter(protocol)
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
            resume_file = None
            if task_record is not None:
                resume_id = task_record["session_id"]
                locks.enter_context(sessions.dispatch_session_lock(
                    protocol, resume_id, task_id=normalized_task_id, member=member,
                ))
                if adapter.requires_resume_file:
                    resume_file = adapter.find_resume_file(
                        resume_id, task_record, cwd=cwd, sessions=sessions,
                    )
            elif fresh_session:
                resume_id = None
            elif record and sessions.is_valid_session_id(resume_id):
                bound_task = record.get("last_task_id")
                if normalized_task_id != bound_task and (normalized_task_id is not None or record.get("task_indexed")):
                    rebuilt_reason = f"task_id_changed:{bound_task or 'unset'}->{normalized_task_id or 'unset'}"
                    resume_id = None
            current_resume = resume_id if sessions.is_valid_session_id(resume_id) else None
            if current_resume is not None and task_record is None:
                locks.enter_context(sessions.dispatch_session_lock(
                    protocol, current_resume, task_id=normalized_task_id, member=member,
                ))
            recover_pi = bool(adapter.supports_auto_recovery)
            recovery_code = None
            failed_pi_usage = None

            def persist(
                session_id: str, *, status: str = "completed",
                parsed: dict[str, Any] | None = None, error: str | None = None,
            ) -> None:
                parsed = parsed or {}
                usage = parsed.get("usage")
                measured_context = parsed.get("context_tokens")
                if not adapter.uses_parsed_context_tokens:
                    measured_context = sessions.explicit_context_tokens(usage)
                if normalized_task_id is not None:
                    path = resume_file if session_id == current_resume else None
                    if adapter.requires_resume_file and path is None:
                        path = adapter.find_session_file(session_id, None, sessions=sessions)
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
                return f"[ERROR] {_strict_resume_error(current_resume, reason)}", (parsed or {}).get("usage")

            deadline = time.monotonic() + timeout_sec if recover_pi and timeout_sec is not None else None
            for attempt in range(2):
                fresh_id = str(uuid.uuid4()) if adapter.needs_fresh_session_id and not current_resume else None
                with tempfile.TemporaryDirectory(prefix="cowork-session-") as tmpdir:
                    output_file = str(Path(tmpdir) / "output.txt") if adapter.uses_output_file else None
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
                        attach_paths=attach_paths,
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
                            on_stdout_line=on_stdout_line,
                            on_process_start=on_process_start,
                        )
                    except subprocess.TimeoutExpired as exc:
                        reason = f"执行超时（>{timeout_sec}s）"
                        partial = adapter.parse_timeout_output(
                            exc.stdout, output_file=output_file, sessions=sessions,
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
                        return f"[ERROR] {member} {reason}", partial.get("usage")
                    except Exception as exc:
                        if task_record is not None or recovery_code:
                            return failed_resume(f"启动 {member} 失败: {exc!r}", {"usage": failed_pi_usage})
                        return f"[ERROR] 启动 {member} 失败: {exc!r}", None
                    if recover_pi:
                        parsed = adapter.parse_headless_output(
                            res.stdout, output_file=output_file, sessions=sessions,
                        )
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
                            err_msg = _maybe_auto_cooldown(
                                member,
                                f"[ERROR] {member} {reason}\n[session_id: {expected_sid}]",
                                team=team,
                                raw_texts=(pi_error, res.stdout, res.stderr),
                                task_kind=task_kind,
                                reviewer=reviewer,
                            )
                            return err_msg, parsed.get("usage")
                    if res.returncode == 0:
                        if not recover_pi:
                            parsed = adapter.parse_headless_output(
                                res.stdout, output_file=output_file, sessions=sessions,
                            )
                        parsed_sid = parsed.get("session_id")
                        if task_record is not None:
                            if parsed_sid and parsed_sid != current_resume:
                                return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                            if parsed.get("error"):
                                err_msg, err_usage = failed_resume(parsed["error"], parsed)
                                err_msg = _maybe_auto_cooldown(
                                    member, err_msg, team=team,
                                    raw_texts=(parsed.get("error"), res.stdout, res.stderr),
                                    task_kind=task_kind,
                                    reviewer=reviewer,
                                )
                                return err_msg, err_usage
                            if not parsed_sid:
                                return failed_resume("worker 未返回可核验的 session_id", parsed)
                        if parsed.get("error"):
                            err_msg = _maybe_auto_cooldown(
                                member,
                                f"[ERROR] {member} {parsed['error']}",
                                team=team,
                                raw_texts=(parsed.get("error"), res.stdout, res.stderr),
                                task_kind=task_kind,
                                reviewer=reviewer,
                            )
                            return err_msg, parsed.get("usage")
                        session_id = parsed_sid or current_resume or fresh_id
                        if sessions.is_valid_session_id(session_id):
                            persist(session_id, parsed=parsed)
                        elif normalized_task_id is not None:
                            return f"[ERROR] {member} 未返回会话 ID，无法登记任务会话", parsed.get("usage")
                        out = str(parsed.get("text") or "").strip() or "(执行完成，无标准输出)"
                        if adapter.appends_session_suffix and sessions.is_valid_session_id(session_id):
                            out = f"{out}\n\n[session_id: {session_id}]"
                        return (
                            _spill_long_output(out, label=member, max_chars=effective_max_chars, log_dir=log_dir),
                            parsed.get("usage"),
                        )
                    if task_record is not None or recovery_code:
                        reason = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:300]
                        err_msg, err_usage = failed_resume(f"exit={res.returncode} {reason}".strip(), parsed if recovery_code else None)
                        err_msg = _maybe_auto_cooldown(
                            member, err_msg, team=team, raw_texts=(res.stdout, res.stderr),
                            task_kind=task_kind,
                            reviewer=reviewer,
                        )
                        return err_msg, err_usage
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
                    if adapter.persists_failed_session_id and sessions.is_valid_session_id(failed_session_id):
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
                    spilled = _spill_long_output(
                        err_out,
                        label=f"{member}-err",
                        max_chars=effective_max_chars,
                        log_dir=log_dir,
                    )
                    spilled = _maybe_auto_cooldown(
                        member, spilled, team=team, raw_texts=(res.stdout, res.stderr),
                        task_kind=task_kind,
                        reviewer=reviewer,
                    )
                    return spilled, None
            return f"[ERROR] {member} 会话续接失败并已重建后仍失败", None
    except (ValueError, OSError) as exc:
        return f"[ERROR] 会话绑定失败: {exc}", None




def _fallback_hint_for_dispatch(
    member: str,
    *,
    team: dict[str, Any] | None,
    task_kind: str | None = None,
    reviewer: str | None = None,
    author: str | None = None,
) -> str:
    """Compute cross-family fallback channels excluding counterpart role's family."""
    resolved_team = load_team() if team is None else team
    exclude_members: list[str] = []
    exclude_families: list[str] = []
    for counterpart in (reviewer, author):
        if isinstance(counterpart, str) and counterpart.strip():
            try:
                cid = resolve_member_id(counterpart, resolved_team)
                exclude_members.append(cid)
                fam = (resolved_team.get("members", {}).get(cid) or {}).get("family")
                if isinstance(fam, str) and fam.strip():
                    exclude_families.append(fam)
            except ValueError:
                pass
    return quota.format_fallback_hint(
        member,
        task_kind=task_kind,
        exclude_families=exclude_families,
        exclude_members=exclude_members,
        team=resolved_team,
    )


def _maybe_auto_cooldown(
    member: str,
    error_output: str,
    *,
    team: dict[str, Any] | None,
    raw_texts: Sequence[str | None] = (),
    task_kind: str | None = None,
    reviewer: str | None = None,
    author: str | None = None,
) -> str:
    """Auto-record a cross-session cooldown when a failed dispatch hits 429 / usage limit."""
    parts = [part for part in (error_output, *raw_texts) if isinstance(part, str) and part.strip()]
    if not parts:
        return error_output
    combined = "\n".join(parts)
    try:
        recorded = quota.auto_record_cooldown(member, combined, team=team)
    except Exception as exc:
        logger.warning("auto_cooldown failed member=%s err=%s", member, exc)
        return error_output
    if not recorded:
        return error_output
    logger.warning(
        "auto_cooldown recorded member=%s reset_at=%s reason=%s",
        recorded["member"],
        recorded["reset_at"],
        recorded["reason"],
    )
    notice = (
        f"\n[auto-cooldown: 已自动登记 {recorded['member']} 冷却至 {recorded['reset_at']}，"
        "跨会话派单将立即拦截]"
    )
    fallback = _fallback_hint_for_dispatch(
        recorded["member"],
        team=team,
        task_kind=task_kind,
        reviewer=reviewer,
        author=author,
    )
    return error_output + notice + fallback


def _pi_session_messages(path: Path) -> list[dict[str, Any]]:
    return pi_adapter.pi_session_messages(path)



def _pi_message_text(message: dict[str, Any]) -> str:
    return pi_adapter.pi_message_text(message)



def _pi_message_has_tool_call(message: dict[str, Any]) -> bool:
    return pi_adapter.pi_message_has_tool_call(message)



def _content_text(content: Any) -> str:
    return adapter_base.content_text(content)



def _jsonl_rows(path: Path) -> list[dict[str, Any]]:
    return adapter_base.jsonl_rows(path)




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
    try:
        adapter = get_adapter(protocol)
    except ValueError as exc:
        raise ValueError(f"不支持交互终端协议的成员: {protocol!r}") from exc
    if protocol == "pi":
        pi_bin = resolve_bin("pi", default_path="~/.local/bin/pi") or shutil.which("pi")
        if not pi_bin:
            raise ValueError("未找到 pi 可执行文件，无法打开交互式终端")
        executable = str(pi_bin)
    elif protocol == "deepseek" and not executable:
        executable = resolve_bin("ds", default_path="/usr/local/bin/ds") or "ds"
    return adapter.build_interactive_command(
        executable=executable, meta=meta, cwd=cwd, session_id=session_id,
        resume=resume, resume_file=resume_file,
    )



def _find_task_session_file(protocol: str, session_id: str, entry: dict[str, Any] | None = None) -> Path | None:
    sessions.validate_session_id(session_id)
    try:
        adapter = get_adapter(protocol)
    except ValueError:
        if isinstance(entry, dict) and isinstance(entry.get("session_file"), str) and entry["session_file"]:
            path = Path(entry["session_file"])
            try:
                return path.resolve() if path.is_file() else None
            except OSError:
                return None
        return None
    return adapter.find_session_file(session_id, entry, sessions=sessions)



def _agy_resume_file(session_id: str) -> Path:
    return agy_adapter.agy_resume_file(session_id, sessions=sessions)



def _pi_resume_file(session_id: str, entry: dict[str, Any], cwd: str) -> Path:
    return pi_adapter.pi_resume_file(session_id, entry, cwd, sessions=sessions)



def _squash_text(text: Any) -> str:
    return adapter_base.squash_text(text)



def _prompt_matches(text: Any, prompt_squash: str) -> bool:
    return adapter_base.prompt_matches(text, prompt_squash)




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
    allow_cache: bool = False,
    effective_max_chars: int,
    log_dir: Path | None,
    source: str,
    budget_attempt_id: str | None,
    main_identity: tuple[str, str] | None = None,
    reviewer: str | None = None,
    author: str | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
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

            attempt_id = _budget_begin(
                "deepseek", team, prompt=instruction, meta=meta,
                task_kind=task_kind, task_profile=task_profile, source=source,
                task_id=task_id, attempt_id=budget_attempt_id,
                role=_attempt_role(member, task_kind=task_kind, source=source),
            )
            started = time.perf_counter()
            discovered: dict[str, str | None] = {"session_id": resume_id}
            _monitor_call(
                monitor.record_run_start,
                attempt_id,
                task_id=task_id,
                member=member,
                worker="deepseek",
                role=_attempt_role(member, task_kind=task_kind, source=source),
                model=meta.get("model"),
                effort=meta.get("effective_effort"),
                mode=mode,
                cwd=cwd,
                pid=os.getpid(),
                session_id=resume_id,
            )
            stream_handler = _stream_monitor_handler(
                attempt_id, "deepseek", discovered, on_stdout_line=on_stdout_line,
            )
            def _record_deepseek_pid(child_pid: int) -> None:
                _monitor_call(monitor.record_run_pid, attempt_id, child_pid)
            stdout = ""
            final_text = ""
            unknown_session = False
            try:
                result = _run_command(
                    command,
                    cwd=cwd,
                    env=subprocess_env(),
                    timeout_sec=timeout_sec,
                    input_text=instruction,
                    on_stdout_line=stream_handler,
                    on_process_start=_record_deepseek_pid,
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
            except Exception as exc:
                outcome, error = "error", repr(exc)
                final_text = f"[ERROR] 启动 {command[0]} 失败: {exc!r}"

            ids, usage = sessions.parse_deepseek_session_output(stdout)
            monitor_session_id = discovered.get("session_id") or resume_id
            if ids and len(ids) == 1:
                monitor_session_id = next(iter(ids))
            if task_id is not None:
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
                            owner_main=main_identity,
                        )
                        monitor_session_id = session_id
                    except (ValueError, OSError) as exc:
                        if outcome == "ok":
                            outcome = "error"
                        error = f"DeepSeek 任务会话 {session_id} 登记失败: {exc}"
                        final_text = f"{final_text}\n[ERROR] {error}" if final_text.startswith("[ERROR]") else f"[ERROR] {error}"

            _budget_finish(
                attempt_id, outcome=outcome, output=final_text,
                duration_ms=(time.perf_counter() - started) * 1000, error=error,
                usage=usage or None,
            )
            _monitor_call(
                monitor.record_run_end,
                attempt_id,
                outcome=outcome,
                duration_ms=(time.perf_counter() - started) * 1000,
                session_id=monitor_session_id,
                usage=usage or None,
                error=error,
            )
            spilled = _spill_long_output(
                final_text, label=member, max_chars=effective_max_chars, log_dir=log_dir,
            )
            if outcome == "error":
                spilled = _maybe_auto_cooldown(
                    "deepseek", spilled, team=team, raw_texts=(error, final_text, stdout),
                    task_kind=task_kind,
                    reviewer=reviewer,
                    author=author,
                )
            return spilled
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"




def _prepare_deepseek_execution(
    team: dict[str, Any],
    raw_prompt: str,
    *,
    task_kind: str | None,
    read_only: bool,
    skip_standard_prompt: bool,
    reviewer: str | None = None,
    author: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Check DeepSeek quota, resolve ds/deepseek binary, and build standardized instruction."""
    try:
        quota.check_available("deepseek", team=team)
    except ValueError as exc:
        hint = _fallback_hint_for_dispatch(
            "deepseek", team=team, task_kind=task_kind, reviewer=reviewer, author=author,
        )
        return None, None, f"[ERROR] {exc}{hint}"
    spec = _deepseek_spec(team)
    executable = resolve_bin(spec["executable"], default_path=spec["default_path"])
    if not executable and spec["fallback_executable"]:
        executable = resolve_bin(spec["fallback_executable"])
    if not executable:
        return None, None, "[ERROR] 未找到 ds 或 deepseek 可执行文件"
    instruction = _deepseek_instruction(raw_prompt)
    try:
        instruction = apply_standard_prompt(
            "deepseek",
            instruction,
            task_kind=task_kind,
            read_only=read_only,
            skip_standard_prompt=skip_standard_prompt,
            team=team,
        )
    except ValueError as exc:
        return None, None, f"[ERROR] {exc}"
    return executable, instruction, None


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
    attach_paths: Sequence[str | Path] | None = None,
    skip_standard_prompt: bool,
    allow_self_cli: bool,
    max_return_chars: int | None,
    log_dir: Path | None,
    context_files: Sequence[str] | None,
    include_diff: bool,
    main_cli: str | None,
    main_session_id: str | None,
    main_identity: tuple[str, str] | None = None,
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
        team, _specs, _command, meta = validate_cli_dispatch(
            member,
            prompt,
            terminal=False,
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
            attach_paths=attach_paths,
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
    executable, instruction, err = _prepare_deepseek_execution(
        team, packed_prompt, task_kind=task_kind, read_only=(mode == "read-only"),
        skip_standard_prompt=skip_standard_prompt, reviewer=reviewer,
    )
    if err is not None:
        return err
    assert executable is not None and instruction is not None

    command = _deepseek_headless_command(executable, meta)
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
        main_identity=main_identity,
        reviewer=reviewer,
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
    attach_paths: Sequence[str | Path] | None = None,
    skip_standard_prompt: bool = False,
    allow_cache: bool = False,
    terminal: bool = False,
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
    if member in DEEPSEEK_CHANNELS and terminal is False:
        try:
            explicit_main_identity = sessions.normalize_main_identity(main_cli, main_session_id)
            deepseek_main_identity = explicit_main_identity or (
                None if _background else sessions.get_active_main()
            )
        except ValueError as exc:
            return f"[ERROR] {exc}"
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
            attach_paths=attach_paths,
            skip_standard_prompt=skip_standard_prompt,
            allow_self_cli=allow_self_cli,
            max_return_chars=max_return_chars,
            log_dir=log_dir,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
            main_identity=deepseek_main_identity,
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
            terminal=terminal,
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
            attach_paths=attach_paths,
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
        hint = _fallback_hint_for_dispatch(member, team=team, task_kind=task_kind, reviewer=reviewer)
        return f"[ERROR] {exc}{hint}"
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
                role=_attempt_role(member, task_kind=task_kind, source="dispatch_cli_bound"),
            )
        except (ValueError, OSError) as exc:
            return f"[ERROR] {exc}"
        started = time.perf_counter()
        result, dispatch_usage = _dispatch_bound_cli(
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
            attach_paths=attach_paths,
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
            reviewer=reviewer,
            attempt_id=attempt_id,
        )
        _budget_finish(
            attempt_id,
            outcome=_outcome_from_text(result),
            output=result,
            duration_ms=(time.perf_counter() - started) * 1000,
            usage=dispatch_usage,
        )
        return result
    if main_identity is not None and protocol is None:
        logger.warning("dispatch_cli member=%s has no session binding protocol; using one-shot", member)
    logger.info("dispatch_cli member=%s model=%s effort=%s cwd=%s", member, meta["model"], meta["effort"], cwd)
    try:
        attempt_id = _budget_begin(
            member, team, prompt=effective_prompt, meta=meta,
            task_kind=task_kind, task_profile=task_profile, source="dispatch_cli",
            task_id=task_id, attempt_id=_budget_attempt_id,
            role=_attempt_role(member, task_kind=task_kind, source="dispatch_cli"),
        )
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"
    started = time.perf_counter()
    one_shot_protocol = sessions.protocol_for(spec)
    discovered: dict[str, str | None] = {"session_id": None}
    _monitor_call(
        monitor.record_run_start,
        attempt_id,
        task_id=sessions.normalize_task_id(task_id),
        member=member,
        worker=spec.get("member_id") or member,
        role=_attempt_role(member, task_kind=task_kind, source="dispatch_cli"),
        model=meta.get("model"),
        effort=meta.get("effective_effort"),
        mode=sessions.worker_mode(member, spec),
        cwd=cwd,
        pid=os.getpid(),
    )
    stream_handler = _stream_monitor_handler(
        attempt_id, one_shot_protocol, discovered,
    )
    def _record_oneshot_pid(child_pid: int) -> None:
        _monitor_call(monitor.record_run_pid, attempt_id, child_pid)

    def finish_monitor(outcome: str, *, error: str | None = None) -> None:
        _monitor_call(
            monitor.record_run_end,
            attempt_id,
            outcome=outcome,
            duration_ms=(time.perf_counter() - started) * 1000,
            session_id=discovered.get("session_id"),
            error=error,
        )

    try:
        res = _run_command(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            terminal=terminal,
            terminal_label=member,
            on_stdout_line=stream_handler,
            on_process_start=_record_oneshot_pid,
        )
    except subprocess.TimeoutExpired as exc:
        _budget_finish(
            attempt_id, outcome="timeout",
            duration_ms=(time.perf_counter() - started) * 1000,
            error=f"timeout>{timeout_sec}s",
        )
        finish_monitor("timeout", error=f"timeout>{timeout_sec}s")
        message = f"[ERROR] {member} 执行超时（>{timeout_sec}s）"
        if member != "codex_ro":
            return message
        return codex_adapter.format_timeout_message(
            member, timeout_sec, exc.stderr or "", prompt,
            transport_debug=transport_debug, transport_summary_fn=_transport_summary,
        )
    except Exception as exc:
        _budget_finish(
            attempt_id, outcome="error",
            duration_ms=(time.perf_counter() - started) * 1000,
            error=repr(exc),
        )
        finish_monitor("error", error=repr(exc))
        return f"[ERROR] 启动 {member} 失败: {exc!r}"

    if res.returncode == 0:
        out = res.stdout.strip() or "(执行完成，无标准输出)"
        _budget_finish(
            attempt_id, outcome="ok", output=out,
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        finish_monitor("ok")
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
    finish_monitor("error", error=f"exit={res.returncode}")
    spilled = _spill_long_output(err_out, label=f"{member}-err", max_chars=effective_max_chars, log_dir=log_dir)
    return _maybe_auto_cooldown(
        member, spilled, team=team, raw_texts=(res.stdout, res.stderr),
        task_kind=task_kind, reviewer=reviewer,
    )


def _deepseek_instruction(task: str) -> str:
    return deepseek_adapter.deepseek_instruction(task)



def _extract_deepseek_final_text(raw_stdout: str, returncode: int) -> tuple[bool, str]:
    return deepseek_adapter.extract_deepseek_final_text(raw_stdout, returncode)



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
    terminal: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[str, dict[str, Any]]:
    data = load_team()
    _check_terminal_policy(data, "deepseek", terminal)
    _validate_context_files(context_files)
    instruction = task.strip() if isinstance(task, str) else ""
    if not instruction:
        raise ValueError("DeepSeek 任务不能为空")
    if timeout_sec is not None and (type(timeout_sec) is not int or timeout_sec <= 0):
        raise ValueError("DeepSeek 超时必须为正整数或 None（不限超时）")
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("DeepSeek 派单必须显式指定 task_kind")
    _, meta = build_deepseek_command(
        "", effort, task_kind=task_kind, patch_dir=patch_dir, team=data,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )
    if task_kind != TaskKind.RESEARCH.value and author is None:
        raise ValueError("DeepSeek 非 research 派单必须显式指定 author 以核验跨家族审阅")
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
    terminal: bool = False,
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
            terminal=terminal,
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

    executable, instruction, err = _prepare_deepseek_execution(
        data, instruction, task_kind=task_kind, read_only=True,
        skip_standard_prompt=skip_standard_prompt, author=author,
    )
    if err is not None:
        return err
    assert executable is not None and instruction is not None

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
    return _dispatch_deepseek_headless(
        "deepseek", command, instruction, cwd=cwd, timeout_sec=timeout_sec,
        team=data, meta=meta, task_kind=task_kind, task_profile=task_profile,
        task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
        effective_max_chars=effective_max_chars, log_dir=log_dir,
        source="dispatch_deepseek", budget_attempt_id=_budget_attempt_id,
        main_identity=sessions.get_active_main(),
        author=author,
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
