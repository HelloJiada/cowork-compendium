"""Real-time observability for dispatches (events, live timeline, run snapshots).

State lives under ``STATE_DIR / "monitor"`` and can be isolated in tests with
``COWORK_MONITOR_DIR`` or by patching ``monitor.MONITOR_DIR``.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import budget, sessions
from .config import ROOT, STATE_DIR

logger = logging.getLogger("cowork.monitor")

MONITOR_DIR = STATE_DIR / "monitor"
MONITOR_SESSION = "cowork-monitor"
MAX_RECENT_RUNS = 50
EVENTS_MAX_BYTES = 2 * 1024 * 1024
EVENTS_KEEP_LINES = 500
_MAX_SUMMARY_CHARS = 160
_DEFAULT_MONITOR_DIR = MONITOR_DIR
_DEFAULT_STATE_DIR = STATE_DIR


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(_now() if ts is None else ts))


def _clock() -> str:
    return time.strftime("%H:%M:%S", time.localtime())


def _monitor_dir() -> Path:
    override = os.environ.get("COWORK_MONITOR_DIR")
    if override and override.strip():
        return Path(override).expanduser().absolute()
    if MONITOR_DIR != _DEFAULT_MONITOR_DIR:
        return Path(MONITOR_DIR).expanduser().absolute()
    if STATE_DIR != _DEFAULT_STATE_DIR:
        return Path(STATE_DIR).expanduser().absolute() / "monitor"
    return Path(MONITOR_DIR).expanduser().absolute()


def _check_path(path: Path) -> Path:
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor not in (Path("/var"), Path("/tmp")):
            raise ValueError(f"拒绝软链接监控路径: {cursor}")
    return path


def _ensure_dir() -> Path:
    directory = _check_path(_monitor_dir())
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


@contextmanager
def _lock() -> Iterator[Path]:
    directory = _ensure_dir()
    lock_path = _check_path(directory / "monitor.lock")
    fd = os.open(
        str(lock_path),
        os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _load_runs(directory: Path) -> list[dict[str, Any]]:
    path = directory / "runs.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("monitor runs read failed path=%s err=%s", path, exc)
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, dict):
        rows = data.get("runs")
    elif isinstance(data, list):
        rows = data
    else:
        return []
    if not isinstance(rows, list):
        return []
    return [
        dict(row) for row in rows
        if isinstance(row, dict) and isinstance(row.get("attempt_id"), str) and row.get("attempt_id")
    ]


def _write_runs(directory: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    running = [row for row in rows if row.get("status") == "running"]
    finished = [row for row in rows if row.get("status") != "running"]
    running.sort(key=lambda row: row.get("updated_ts") or 0, reverse=True)
    finished.sort(key=lambda row: row.get("updated_ts") or 0, reverse=True)
    kept = sorted(
        running + finished[:MAX_RECENT_RUNS],
        key=lambda row: row.get("updated_ts") or 0,
        reverse=True,
    )
    payload = {"schema_version": 1, "updated_at": _iso(), "runs": kept}
    target = _check_path(directory / "runs.json")
    fd, tmp_name = tempfile.mkstemp(prefix=".runs.", dir=str(directory))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return kept


def _rotate_events_if_needed(path: Path) -> None:
    try:
        if path.stat().st_size <= EVENTS_MAX_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        kept = lines[-EVENTS_KEEP_LINES:]
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("monitor events rotation failed path=%s err=%s", path, exc)


def _append_event(directory: Path, event: dict[str, Any]) -> None:
    path = _check_path(directory / "events.jsonl")
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
    _rotate_events_if_needed(path)


def _append_live(directory: Path, message: str) -> None:
    clean = " ".join(str(message).split())
    path = _check_path(directory / "live.log")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{_clock()} {clean}\n")
        stream.flush()
        os.fsync(stream.fileno())


def _clean_summary(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    collapsed = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if not collapsed:
        return None
    if len(collapsed) > _MAX_SUMMARY_CHARS:
        collapsed = collapsed[: _MAX_SUMMARY_CHARS - 1].rstrip() + "…"
    return collapsed


def _extract_text(value: Any, *, depth: int = 0) -> str:
    if depth > 4 or value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "content", "message", "result", "response", "delta", "summary", "last_agent_message"):
            if key in value:
                found = _extract_text(value[key], depth=depth + 1)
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
            text = _extract_text(item, depth=depth + 1)
            if text:
                parts.append(text)
        return " ".join(parts)
    return ""


def _valid_session_id(value: Any) -> str | None:
    return value if sessions.is_valid_session_id(value) else None


def _extract_session_id(protocol: str, obj: dict[str, Any]) -> str | None:
    direct_keys = (
        "session_id", "thread_id", "conversation_id", "sessionId", "sessionID",
        "conversationId", "threadId",
    )
    for key in direct_keys:
        found = _valid_session_id(obj.get(key))
        if found:
            return found
    if protocol == "pi" and obj.get("type") == "session":
        found = _valid_session_id(obj.get("id"))
        if found:
            return found
    for key in ("data", "thread", "conversation", "session", "message", "result"):
        nested = obj.get(key)
        if isinstance(nested, dict):
            for ident_key in direct_keys + ("id",):
                found = _valid_session_id(nested.get(ident_key))
                if found:
                    return found
    return None


def _codex_summary(obj: dict[str, Any]) -> str | None:
    kind = str(obj.get("type") or "")
    item = obj.get("item")
    if isinstance(item, dict):
        item_type = str(item.get("type") or "")
        text = _extract_text(item)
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
        return _extract_text(obj.get("error")) or _extract_text(obj.get("message")) or "error"
    if kind == "event_msg":
        payload = obj.get("payload")
        if isinstance(payload, dict):
            ptype = str(payload.get("type") or "")
            if ptype == "token_count":
                return "token_count"
            text = _extract_text(payload)
            if text:
                return text
            if ptype:
                return f"event:{ptype}"
    for key in ("text", "message", "error", "delta"):
        text = _extract_text(obj.get(key))
        if text:
            return text
    return None


def _deepseek_summary(obj: dict[str, Any]) -> str | None:
    kind = str(obj.get("type") or "")
    if kind == "final":
        text = _extract_text(obj.get("text")) or _extract_text(obj)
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
        return _extract_text(obj.get("error")) or _extract_text(obj.get("message")) or kind
    text = _extract_text(obj)
    if text:
        return text
    if kind:
        return kind
    return None


def _pi_summary(obj: dict[str, Any]) -> str | None:
    kind = str(obj.get("type") or "")
    if kind == "session":
        return "session started"
    if kind in ("message_update", "message_start", "message_end", "turn_end", "message"):
        message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        text = _extract_text(message)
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
                    text = _extract_text(item)
                    if text:
                        return text
        return "agent_end"
    if kind in ("error", "auto_retry_start"):
        return _extract_text(obj.get("error")) or _extract_text(obj) or kind
    text = _extract_text(obj)
    if text:
        return text
    if kind and kind not in ("message_update",):
        return kind
    return None


def _claude_summary(obj: dict[str, Any]) -> str | None:
    kind = str(obj.get("type") or "")
    if kind == "stream_event":
        event = obj.get("event")
        if isinstance(event, dict):
            text = _extract_text(event)
            if text:
                return text
            nested_type = event.get("type")
            if isinstance(nested_type, str) and nested_type:
                return nested_type
    if kind == "assistant":
        message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                        return f"tool:{block['name']}"
                    text = _extract_text(block)
                    if text:
                        return text
        text = _extract_text(message)
        if text:
            return text
    if kind == "result":
        if obj.get("is_error"):
            return _extract_text(obj.get("result")) or "error"
        text = _extract_text(obj.get("result")) or _extract_text(obj.get("text"))
        if text:
            return text
        return "result"
    if kind == "system":
        subtype = obj.get("subtype")
        return f"system:{subtype}" if subtype else "system"
    if kind in ("user", "tool_result"):
        text = _extract_text(obj)
        if text:
            return text
    if kind in ("error",):
        return _extract_text(obj.get("error")) or _extract_text(obj.get("message")) or "error"
    text = _extract_text(obj)
    if text:
        return text
    if kind:
        return kind
    return None


def _agy_summary(obj: dict[str, Any]) -> str | None:
    kind = str(obj.get("type") or obj.get("event") or "")
    status = obj.get("status")
    if isinstance(status, str) and status.lower() in ("error", "failed", "failure"):
        detail = obj.get("error") or obj.get("message") or obj.get("response") or status
        return _extract_text(detail) or status
    text = _extract_text(obj.get("response")) or _extract_text(obj.get("message"))
    if isinstance(obj.get("content"), (str, list, dict)):
        text = text or _extract_text(obj.get("content"))
    if text:
        return text
    if kind:
        return kind
    if isinstance(status, str) and status:
        return f"status:{status}"
    return None


def _quick_summary(obj: dict[str, Any]) -> str | None:
    status = obj.get("status")
    status_text = status.strip() if isinstance(status, str) and status.strip() else ""
    if obj.get("ok") is True and status == "ok":
        text = _extract_text(obj.get("text"))
        return text or "status:ok"
    detail = obj.get("error") or obj.get("message")
    detail_text = detail.strip() if isinstance(detail, str) and detail.strip() else ""
    if status_text and detail_text:
        return f"{status_text}: {detail_text}"
    if detail_text:
        return detail_text
    if status_text:
        return f"status:{status_text}"
    text = _extract_text(obj.get("text"))
    if text:
        return text
    return None


def _grok_summary(obj: dict[str, Any]) -> str | None:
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
            text = _extract_text(obj.get(key))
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
        text = _extract_text(message) if message is not None else ""
        if not text:
            text = _extract_text(obj.get("text"))
        return text or "assistant"
    if kind == "result":
        if obj.get("is_error") is True:
            detail = (
                obj.get("error")
                or obj.get("message")
                or obj.get("result")
                or obj.get("text")
            )
            return _extract_text(detail) or "result:error"
        text = _extract_text(obj.get("result")) or _extract_text(obj.get("text"))
        if text:
            return text
        return f"result:{subtype_text}" if subtype_text else "result"
    if kind == "error":
        return (
            _extract_text(obj.get("error"))
            or _extract_text(obj.get("message"))
            or "error"
        )
    text = _extract_text(obj)
    if text:
        return text
    return kind or None


def summarize_stream_line(protocol: str, line: str) -> tuple[str | None, str | None]:
    """Parse one JSON stdout line into ``(short_summary, discovered_session_id)``.

    Never raises: malformed/non-JSON/irrelevant lines return ``(None, None)``.
    """
    try:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if not isinstance(line, str):
            return None, None
        stripped = line.strip()
        if not stripped.startswith("{"):
            return None, None
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            return None, None
        if not isinstance(protocol, str):
            return None, None
        proto = protocol.strip().lower()
        aliases = {
            "ds": "deepseek", "deepseek_ro": "deepseek", "deepseek_rw": "deepseek",
            "gemini_pi": "pi", "antigravity": "agy",
            "agy_worker": "agy", "agy_ro": "agy", "agy_rw": "agy",
            "aws_quick": "quick",
            "grok": "grok", "grok_ro": "grok", "grok_rw": "grok",
            "doubao": "doubao", "doubao_ro": "doubao", "doubao_rw": "doubao",
            "codebuddy": "codebuddy", "codebuddy_ro": "codebuddy", "codebuddy_rw": "codebuddy",
            "codex_ro": "codex", "codex_rw": "codex",
            "claude_adb": "claude",
        }
        proto = aliases.get(proto, proto)
        session_id = _extract_session_id(proto, obj)
        if proto == "codex":
            summary = _codex_summary(obj)
        elif proto == "deepseek":
            summary = _deepseek_summary(obj)
        elif proto == "pi":
            summary = _pi_summary(obj)
        elif proto == "claude":
            summary = _claude_summary(obj)
        elif proto == "agy":
            summary = _agy_summary(obj)
        elif proto == "quick":
            summary = _quick_summary(obj)
        elif proto in ("grok", "doubao", "codebuddy"):
            summary = _grok_summary(obj)
        else:
            summary = _extract_text(obj) or None
        summary = _clean_summary(summary)
        if summary is None and session_id is not None:
            summary = "会话已建立"
        return summary, session_id
    except Exception:
        return None, None


def _find_run(rows: list[dict[str, Any]], attempt_id: str) -> dict[str, Any] | None:
    for row in rows:
        if row.get("attempt_id") == attempt_id:
            return row
    return None


def record_run_start(
    attempt_id: str,
    *,
    task_id: str | None = None,
    member: str,
    worker: str | None = None,
    role: str = "author",
    model: str | None = None,
    effort: str | None = None,
    mode: str | None = None,
    cwd: str | None = None,
    pid: int | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("attempt_id 必须是非空字符串")
    with _lock() as directory:
        rows = _load_runs(directory)
        existing = _find_run(rows, attempt_id) or {}
        now = _now()
        record = {
            "attempt_id": attempt_id,
            "task_id": task_id,
            "member": member,
            "worker": worker or member,
            "role": role or "author",
            "model": model,
            "effort": effort,
            "mode": mode,
            "cwd": str(cwd) if cwd is not None else None,
            "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None,
            "session_id": session_id,
            "status": "running",
            "outcome": None,
            "started_at": existing.get("started_at") or _iso(now),
            "started_ts": existing.get("started_ts") or now,
            "updated_at": _iso(now),
            "updated_ts": now,
            "last_event": "run started",
            "duration_ms": None,
            "usage": None,
            "error": None,
        }
        if existing:
            rows = [record if row.get("attempt_id") == attempt_id else row for row in rows]
        else:
            rows.append(record)
        _write_runs(directory, rows)
        _append_event(directory, {
            "ts": _iso(now),
            "event": "start",
            "attempt_id": attempt_id,
            "task_id": task_id,
            "member": member,
            "worker": worker or member,
            "role": role or "author",
            "model": model,
            "effort": effort,
            "mode": mode,
            "session_id": session_id,
            "pid": record["pid"],
        })
        _append_live(
            directory,
            f"START {member} role={role or 'author'} attempt={attempt_id} "
            f"task={task_id or '-'} mode={mode or '-'}",
        )
        return dict(record)


def record_run_pid(attempt_id: str, pid: int | None) -> dict[str, Any] | None:
    """Attach the live child worker PID to an active monitor run entry."""
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("attempt_id 必须是非空字符串")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    with _lock() as directory:
        rows = _load_runs(directory)
        existing = _find_run(rows, attempt_id)
        if existing is None or existing.get("status") != "running":
            return None
        if existing.get("pid") == pid:
            return dict(existing)
        now = _now()
        existing["pid"] = pid
        existing["updated_at"] = _iso(now)
        existing["updated_ts"] = now
        _write_runs(directory, rows)
        return dict(existing)


def record_run_progress(
    attempt_id: str,
    *,
    summary: str,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("attempt_id 必须是非空字符串")
    clean = _clean_summary(summary)
    if clean is None:
        return None
    with _lock() as directory:
        rows = _load_runs(directory)
        existing = _find_run(rows, attempt_id)
        now = _now()
        if existing is None:
            existing = {
                "attempt_id": attempt_id,
                "task_id": None,
                "member": None,
                "worker": None,
                "role": "author",
                "model": None,
                "effort": None,
                "mode": None,
                "cwd": None,
                "pid": None,
                "session_id": session_id,
                "status": "running",
                "outcome": None,
                "started_at": _iso(now),
                "started_ts": now,
                "duration_ms": None,
                "usage": None,
                "error": None,
            }
            rows.append(existing)
        next_session = session_id or existing.get("session_id")
        if existing.get("last_event") == clean:
            if next_session != existing.get("session_id"):
                existing["session_id"] = next_session
                existing["updated_at"] = _iso(now)
                existing["updated_ts"] = now
                _write_runs(directory, rows)
            return dict(existing)
        existing["last_event"] = clean
        existing["session_id"] = next_session
        existing["updated_at"] = _iso(now)
        existing["updated_ts"] = now
        _write_runs(directory, rows)
        _append_event(directory, {
            "ts": _iso(now),
            "event": "progress",
            "attempt_id": attempt_id,
            "member": existing.get("member"),
            "session_id": next_session,
            "summary": clean,
        })
        _append_live(
            directory,
            f"{existing.get('member') or attempt_id} [{attempt_id}] {clean}",
        )
        return dict(existing)


def _status_for_outcome(outcome: str) -> str:
    normalized = str(outcome or "").strip().lower()
    if normalized in ("ok", "completed", "complete", "success", "succeeded"):
        return "completed"
    if normalized in ("cache_hit", "cached"):
        return "cache_hit"
    if normalized in ("timeout", "timed_out"):
        return "timeout"
    if normalized in ("stopped", "cancelled", "canceled"):
        return "stopped"
    return normalized or "error"


def record_run_end(
    attempt_id: str,
    *,
    outcome: str,
    duration_ms: float | None = None,
    session_id: str | None = None,
    usage: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("attempt_id 必须是非空字符串")
    with _lock() as directory:
        rows = _load_runs(directory)
        existing = _find_run(rows, attempt_id)
        now = _now()
        if existing is None:
            existing = {
                "attempt_id": attempt_id,
                "task_id": None,
                "member": None,
                "worker": None,
                "role": "author",
                "model": None,
                "effort": None,
                "mode": None,
                "cwd": None,
                "pid": None,
                "session_id": session_id,
                "started_at": _iso(now),
                "started_ts": now,
                "last_event": "run started",
            }
            rows.append(existing)
        status = _status_for_outcome(outcome)
        existing.update({
            "status": status,
            "outcome": outcome,
            "session_id": session_id or existing.get("session_id"),
            "duration_ms": (
                round(float(duration_ms), 2)
                if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool)
                else existing.get("duration_ms")
            ),
            "usage": dict(usage) if isinstance(usage, dict) else existing.get("usage"),
            "error": str(error)[:500] if isinstance(error, str) and error else None,
            "ended_at": _iso(now),
            "updated_at": _iso(now),
            "updated_ts": now,
        })
        _write_runs(directory, rows)
        _append_event(directory, {
            "ts": _iso(now),
            "event": "end",
            "attempt_id": attempt_id,
            "member": existing.get("member"),
            "status": status,
            "outcome": outcome,
            "duration_ms": existing.get("duration_ms"),
            "session_id": existing.get("session_id"),
            "usage": existing.get("usage"),
            "error": existing.get("error"),
        })
        duration_text = (
            f"{existing.get('duration_ms')}ms"
            if existing.get("duration_ms") is not None else "-"
        )
        _append_live(
            directory,
            f"END {existing.get('member') or attempt_id} attempt={attempt_id} "
            f"outcome={outcome} duration={duration_text}"
            + (f" error={existing.get('error')}" if existing.get("error") else ""),
        )
        return dict(existing)


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if shutil.which("ps"):
        try:
            proc = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0 and proc.stdout.strip().startswith("Z"):
                return False
        except (OSError, subprocess.SubprocessError):
            pass
    return True


def _resume_command_for(row: dict[str, Any]) -> str | None:
    task_id = row.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        return None
    member = row.get("member") or row.get("worker")
    if not isinstance(member, str) or not member.strip():
        return f"python3 -B manage.py resume --task-id {shlex.quote(task_id)}"
    return (
        f"python3 -B manage.py resume --task-id {shlex.quote(task_id)} "
        f"--member {shlex.quote(member)}"
    )


def list_runs(*, active_only: bool = False, limit: int = 20) -> list[dict[str, Any]]:
    if type(limit) is not int or limit < 1:
        raise ValueError("limit 必须是正整数")
    directory = _monitor_dir()
    if not directory.is_dir():
        return []
    with _lock() as directory:
        rows = _load_runs(directory)
    enriched: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("status") == "running" and isinstance(item.get("pid"), int):
            item["pid_alive"] = _pid_alive(item["pid"])
        if active_only:
            if item.get("status") != "running":
                continue
            if item.get("pid_alive") is False:
                continue
        item["resume_command"] = _resume_command_for(item)
        enriched.append(item)
    enriched.sort(key=lambda row: row.get("updated_ts") or 0, reverse=True)
    return enriched[:limit]


def running_liveness_signature() -> tuple[tuple[str, bool | None], ...]:
    """Read-only liveness fingerprint for currently-running monitor entries."""
    directory = _monitor_dir()
    if not directory.is_dir():
        return ()
    try:
        rows = _load_runs(directory)
    except (OSError, ValueError):
        return ()
    sig: list[tuple[str, bool | None]] = []
    for row in rows:
        if row.get("status") != "running":
            continue
        aid = row.get("attempt_id")
        if not isinstance(aid, str) or not aid:
            continue
        pid = row.get("pid")
        alive = _pid_alive(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
        sig.append((aid, alive))
    sig.sort(key=lambda item: item[0])
    return tuple(sig)


def reconcile_dead_runs(
    *,
    max_age_sec: float = 7200,
    dry_run: bool = False,
) -> int:
    """Mark orphaned running entries in runs.json as stopped/aborted.

    Rows with a recorded PID whose process is already dead are reconciled
    immediately; legacy rows without a PID are reconciled only once older
    than ``max_age_sec``.
    """
    if (
        isinstance(max_age_sec, bool)
        or not isinstance(max_age_sec, (int, float))
        or max_age_sec < 0
    ):
        raise ValueError("max_age_sec 必须是非负数")
    directory = _monitor_dir()
    if not directory.is_dir():
        return 0
    reconciled = 0
    now = _now()
    with _lock() as locked_dir:
        rows = _load_runs(locked_dir)
        changed = False
        for row in rows:
            if row.get("status") != "running":
                continue
            pid = row.get("pid")
            has_pid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
            if has_pid:
                if _pid_alive(pid):
                    continue
                reason = "process_exited_without_end"
            else:
                ts = row.get("updated_ts") or row.get("started_ts")
                if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                    continue
                if now - float(ts) <= max_age_sec:
                    continue
                reason = "stale_running_without_pid"
            reconciled += 1
            if dry_run:
                continue
            row["status"] = "stopped"
            row["outcome"] = "aborted"
            row["error"] = reason
            row["ended_at"] = _iso(now)
            row["updated_at"] = _iso(now)
            row["updated_ts"] = now
            changed = True
            _append_event(locked_dir, {
                "ts": _iso(now),
                "event": "end",
                "attempt_id": row.get("attempt_id"),
                "member": row.get("member"),
                "status": "stopped",
                "outcome": "aborted",
                "error": reason,
            })
            _append_live(
                locked_dir,
                f"END {row.get('member') or row.get('attempt_id')} "
                f"attempt={row.get('attempt_id')} outcome=aborted error={reason}",
            )
        if changed:
            _write_runs(locked_dir, rows)
    return reconciled


def _usage_numbers(usage: Any) -> tuple[int, int, int] | None:
    if not isinstance(usage, dict):
        return None
    normalized = budget._normalize_usage(usage)
    if not normalized:
        return None
    return (
        normalized.get("input_tokens", 0),
        normalized.get("cached_input_tokens", 0),
        normalized.get("output_tokens", 0),
    )


def format_runs(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "(no runs)"
    lines = ["cowork monitor — active & recent dispatch runs"]
    for run in runs:
        if not isinstance(run, dict):
            continue
        status = str(run.get("status") or "unknown")
        member = run.get("member") or run.get("worker") or "-"
        role = run.get("role") or "-"
        mode = run.get("mode") or "-"
        task = run.get("task_id") or "-"
        duration = run.get("duration_ms")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            if duration >= 1000:
                duration_text = f"{duration / 1000:.1f}s"
            else:
                duration_text = f"{duration:.0f}ms"
        else:
            duration_text = "-"
        pid_info = ""
        if "pid_alive" in run:
            pid_info = f" pid_alive={run.get('pid_alive')}"
        lines.append(
            f"- [{status}] {run.get('attempt_id') or '-'} | {member} ({role}/{mode}) "
            f"| task={task} | duration={duration_text}{pid_info}"
        )
        lines.append(f"  progress: {run.get('last_event') or '-'}")
        usage = _usage_numbers(run.get("usage"))
        if usage is not None:
            input_tokens, cached_tokens, output_tokens = usage
            ratio = (cached_tokens / input_tokens) if input_tokens > 0 else 0.0
            lines.append(
                f"  tokens: in={input_tokens} cached={cached_tokens} "
                f"(cache {ratio:.1%}) out={output_tokens}"
            )
        if run.get("error"):
            lines.append(f"  error: {run.get('error')}")
        if run.get("resume_command"):
            lines.append(f"  resume: {run.get('resume_command')}")
    return "\n".join(lines)


def _monitor_command(interval: float) -> str:
    root = shlex.quote(str(ROOT))
    seconds = str(float(interval))
    return (
        f"cd -- {root} && exec python3 -B manage.py monitor --follow "
        f"--interval {seconds}"
    )


def _tmux_run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["tmux", *args], capture_output=True, text=True, timeout=5,
    )


def _attach_monitor_terminal() -> dict[str, Any]:
    try:
        from . import terminal as terminal_io
        if not terminal_io.auto_open_enabled():
            return {}
        return terminal_io.open_new_terminal(
            f"tmux attach -t {MONITOR_SESSION}",
        )
    except Exception as exc:
        logger.warning("monitor terminal attach failed: %s", exc)
        return {"error": str(exc)}


def open_monitor_window(*, interval: float = 1.0, dry_run: bool = False) -> dict[str, Any]:
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval <= 0:
        raise ValueError("interval 必须是正数")
    command = _monitor_command(interval)
    base = {
        "ok": True,
        "dry_run": bool(dry_run),
        "command": command,
        "session": MONITOR_SESSION,
    }
    if dry_run:
        return base
    tmux = shutil.which("tmux")
    if not tmux:
        try:
            from . import terminal as terminal_io
            fields = terminal_io.open_new_terminal(command)
            return {**base, "reused": False, "attached": True, "terminal": fields}
        except Exception as exc:
            return {
                **base,
                "ok": False,
                "reused": False,
                "attached": False,
                "error": f"tmux 不可用且无法打开 macOS Terminal: {exc}",
            }
    reused = False
    attached: dict[str, Any] = {}
    try:
        has = _tmux_run(["has-session", "-t", MONITOR_SESSION])
        if has.returncode == 0:
            windows = _tmux_run(
                ["list-windows", "-t", MONITOR_SESSION, "-F", "#{window_id}"],
            )
            window_ids = [
                line.strip() for line in (windows.stdout or "").splitlines() if line.strip()
            ]
            if windows.returncode == 0 and window_ids:
                reused = True
                clients = _tmux_run(["list-clients", "-t", MONITOR_SESSION, "-F", "#{client_name}"])
                if clients.returncode == 0 and not (clients.stdout or "").strip():
                    attached = _attach_monitor_terminal()
                return {**base, "reused": True, "attached": bool(attached), "window": window_ids[0]}
            _tmux_run(["new-window", "-t", MONITOR_SESSION, "-n", "monitor", command])
            reused = True
        else:
            _tmux_run(["new-session", "-d", "-s", MONITOR_SESSION, "-n", "monitor", command])
        clients = _tmux_run(["list-clients", "-t", MONITOR_SESSION, "-F", "#{client_name}"])
        if clients.returncode == 0 and not (clients.stdout or "").strip():
            attached = _attach_monitor_terminal()
        return {**base, "reused": reused, "attached": bool(attached)}
    except (OSError, subprocess.SubprocessError) as exc:
        return {**base, "ok": False, "reused": reused, "attached": bool(attached), "error": str(exc)}
