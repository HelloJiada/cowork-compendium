"""Persistent worker CLI session bindings keyed by main session and project.

A binding is scoped to ``(main_cli, main_session_id, worker, mode, project_root)``.
Worker CLI session ids are persisted under ``state/sessions/bindings.json`` and
reused through the CLI's native resume mechanism with a separate task index for reuse across main sessions.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from . import config
from .config import STATE_DIR

BINDINGS_FILE = STATE_DIR / "sessions" / "bindings.json"
TASK_SESSIONS_FILE = STATE_DIR / "sessions" / "task_sessions.json"
DEFAULT_TTL_DAYS = 14
SUPPORTED_PROTOCOLS = (
    "codex", "claude", "pi", "agy", "quick", "grok",
    "doubao", "codebuddy",
)
_MAIN_CLI_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_RESUME_FAILURE_PATTERNS = (
    "no conversation found",
    "no rollout",
    "session not found",
    "thread not found",
    "unknown session",
    "invalid session",
    "could not resume",
    "failed to resume",
    "cannot resume",
)
_RESUME_FAILURE_RE = re.compile(
    r"(?:session|thread|conversation|resume)[^\n]{0,80}"
    r"(?:not found|does not exist|unknown|invalid|expired|cannot|failed)"
)


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(_now() if ts is None else ts))


def _bindings_path() -> Path:
    override = os.environ.get("COWORK_SESSIONS_FILE")
    target = Path(override) if override else BINDINGS_FILE
    return target.absolute()


def _check_path(path: Path) -> Path:
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            if cursor in (Path("/var"), Path("/tmp")):
                continue
            raise ValueError(f"拒绝软链接会话路径: {cursor}")
    return path


@contextmanager
def _store_lock() -> Iterator[None]:
    target = _check_path(_bindings_path())
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(target.with_suffix(target.suffix + ".lock"))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def session_lock(key: str) -> Iterator[None]:
    """Serialize dispatches bound to the same worker session."""
    target = _check_path(_bindings_path())
    locks_dir = _check_path(target.parent / "locks")
    locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(locks_dir / f"{key}.lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def normalize_main_identity(
    main_cli: str | None,
    main_session_id: str | None,
) -> tuple[str, str] | None:
    if main_cli is None and main_session_id is None:
        return None
    if not isinstance(main_cli, str) or not isinstance(main_session_id, str):
        raise ValueError("main_cli 与 main_session_id 必须同时提供非空字符串")
    cli = main_cli.strip().lower()
    sid = main_session_id.strip()
    if not cli or not sid:
        raise ValueError("main_cli 与 main_session_id 必须同时提供非空字符串")
    if not _MAIN_CLI_RE.match(cli):
        raise ValueError("main_cli 只能包含字母、数字、点、下划线或连字符")
    if len(sid) > 256 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in sid):
        raise ValueError("main_session_id 包含无效字符或超过 256 字符")
    return cli, sid


def validate_session_id(session_id: Any, field: str = "session_id") -> str:
    if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
        raise ValueError(f"{field} 含无效会话 ID: {session_id!r}")
    return session_id


def is_valid_session_id(session_id: Any) -> bool:
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.match(session_id))


def normalize_task_id(task_id: Any) -> str | None:
    if task_id is None:
        return None
    if not isinstance(task_id, str):
        raise ValueError("task_id 必须是非空字符串或 None")
    cleaned = task_id.strip()
    if not cleaned:
        raise ValueError("task_id 必须是非空字符串或 None")
    if len(cleaned) > 256 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in cleaned):
        raise ValueError("task_id 包含无效字符或超过 256 字符")
    return cleaned


def _nonneg_int(usage: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return int(value)
    return None


def explicit_context_tokens(usage: Any) -> int | None:
    if isinstance(usage, dict):
        return _nonneg_int(usage, "context_tokens", "contextTokens")
    return None


def estimate_context_tokens(usage: Any) -> int:
    """Estimate context size in tokens from a binding's last_usage payload."""
    if not isinstance(usage, dict):
        return 0
    explicit = explicit_context_tokens(usage)
    if explicit is not None:
        return explicit
    base_input = _nonneg_int(usage, "input_tokens", "inputTokens", "prompt_tokens", "input")
    cache_read_sep = _nonneg_int(
        usage,
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cacheReadTokens",
        "cacheRead",
    )
    cache_create_sep = _nonneg_int(usage, "cache_creation_input_tokens")
    cached = _nonneg_int(usage, "cached_input_tokens")
    if cache_read_sep is not None or cache_create_sep is not None:
        return (base_input or 0) + (cache_read_sep or 0) + (cache_create_sep or 0)
    if usage.get("_input_excludes_cache") is True:
        return (base_input or 0) + (cached or 0) + (cache_create_sep or 0)
    if base_input is not None:
        if cached is not None and cached > base_input:
            return base_input + cached
        return base_input
    if cached is not None:
        return cached
    total = _nonneg_int(usage, "total_tokens", "totalTokens")
    return total or 0


def protocol_for(spec: dict[str, Any]) -> str | None:
    binding = ((spec.get("cli_cfg") or {}).get("session_binding"))
    if not isinstance(binding, dict):
        return None
    protocol = binding.get("protocol")
    return protocol if protocol in SUPPORTED_PROTOCOLS else None


def worker_mode(member: str, spec: dict[str, Any]) -> str:
    base_args = list(spec.get("base_args") or [])
    if "--sandbox" in base_args:
        idx = base_args.index("--sandbox")
        if idx + 1 < len(base_args) and not str(base_args[idx + 1]).startswith("-"):
            sandbox = str(base_args[idx + 1])
            return "workspace-write" if sandbox == "workspace" else sandbox
    if member == "codex_ro":
        return "read-only"
    if member == "codex_rw":
        return "workspace-write"
    if member in ("grok_ro", "grok"):
        return "read-only"
    if member == "grok_rw":
        return "workspace-write"
    if member in ("doubao_ro", "doubao", "codebuddy_ro", "codebuddy", "agy_ro", "agy_worker"):
        return "read-only"
    if member in ("doubao_rw", "codebuddy_rw", "agy_rw"):
        return "workspace-write"
    return "default"


def resolve_project_root(cwd: str) -> str:
    raw = cwd if isinstance(cwd, str) and cwd.strip() else os.getcwd()
    try:
        path = Path(os.path.expanduser(raw)).resolve()
    except (OSError, RuntimeError):
        return str(raw)
    if path.is_dir():
        for candidate in (path, *path.parents):
            if (candidate / ".git").exists():
                return str(candidate)
    return str(path)


def binding_scope(
    main_identity: tuple[str, str],
    member: str,
    spec: dict[str, Any],
    cwd: str,
) -> tuple[str, dict[str, Any]]:
    main_cli, main_session_id = main_identity
    project_root = resolve_project_root(cwd)
    mode = worker_mode(member, spec)
    worker = member
    material = json.dumps(
        [main_cli, main_session_id, worker, mode, project_root],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    key = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return key, {
        "main_cli": main_cli,
        "main_session_id": main_session_id,
        "worker": worker,
        "worker_member": spec.get("member_id") or worker,
        "mode": mode,
        "project_root": project_root,
    }


def _load_store() -> dict[str, Any]:
    target = _check_path(_bindings_path())
    try:
        fd = os.open(str(target), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return {"schema_version": 1, "bindings": {}}
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except OSError as exc:
        raise ValueError(f"无法读取会话绑定文件: {target}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("bindings"), dict):
        raise ValueError(f"会话绑定文件格式无效: {target}")
    return data


def _prune(data: dict[str, Any], now: float | None = None) -> None:
    current = _now() if now is None else now
    cutoff = current - DEFAULT_TTL_DAYS * 86400
    bindings = data.get("bindings", {})
    for key in list(bindings):
        record = bindings[key]
        last_used = record.get("last_used_ts") if isinstance(record, dict) else None
        if isinstance(last_used, (int, float)) and last_used < cutoff:
            bindings.pop(key, None)


def _save_store(data: dict[str, Any]) -> None:
    target = _check_path(_bindings_path())
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _prune(data)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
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


def get_binding(key: str) -> dict[str, Any] | None:
    with _store_lock():
        data = _load_store()
    record = data["bindings"].get(key)
    return dict(record) if isinstance(record, dict) else None


def active_main_info() -> dict[str, Any] | None:
    target = _check_path(_bindings_path())
    if not target.is_file():
        return None
    with _store_lock():
        data = _load_store()
    active = data.get("active_main")
    if not isinstance(active, dict):
        return None
    claimed_ts = active.get("claimed_ts")
    if isinstance(claimed_ts, (int, float)) and claimed_ts < _now() - DEFAULT_TTL_DAYS * 86400:
        return None
    try:
        identity = normalize_main_identity(active.get("main_cli"), active.get("main_session_id"))
    except ValueError:
        return None
    if identity is None:
        return None
    return {
        "main_cli": identity[0],
        "main_session_id": identity[1],
        "claimed_at": active.get("claimed_at"),
        "claimed_ts": claimed_ts,
    }


def get_active_main() -> tuple[str, str] | None:
    active = active_main_info()
    if active is None:
        return None
    return active["main_cli"], active["main_session_id"]


def set_active_main(identity: tuple[str, str] | None) -> dict[str, Any]:
    normalized = normalize_main_identity(*(identity or (None, None)))
    if normalized is None:
        raise ValueError("main_cli 与 main_session_id 必须同时提供非空字符串")
    now = _now()
    record = {
        "main_cli": normalized[0],
        "main_session_id": normalized[1],
        "claimed_at": _iso(now),
        "claimed_ts": now,
    }
    with _store_lock():
        data = _load_store()
        data["active_main"] = record
        _save_store(data)
    return dict(record)


def list_bindings() -> list[dict[str, Any]]:
    with _store_lock():
        data = _load_store()
    rows = [dict(record) for record in data["bindings"].values() if isinstance(record, dict)]
    return sorted(rows, key=lambda row: row.get("last_used_ts", 0), reverse=True)


def usage_summary() -> list[dict[str, Any]]:
    """Summarize persisted token usage for cold-start/warm-resume comparison."""
    rows: list[dict[str, Any]] = []
    for record in list_bindings():
        totals = record.get("usage_totals") if isinstance(record.get("usage_totals"), dict) else {}

        def total(*names: str) -> int | float:
            value = 0
            for name in names:
                item = totals.get(name)
                if isinstance(item, (int, float)) and not isinstance(item, bool):
                    value += item
            return value

        raw_input = total("input_tokens", "inputTokens")
        if not raw_input:
            raw_input = total("prompt_tokens") or total("input")
        sep_cache_keys = (
            "cache_read_input_tokens",
            "cache_read_tokens",
            "cacheReadTokens",
            "cacheRead",
        )
        sep_cached = total(*sep_cache_keys)
        gross_cached = total("cached_input_tokens")
        if not gross_cached and not sep_cached:
            gross_cached = total(
                "input_tokens_details.cached_tokens",
                "input_tokens_details.cache_read_tokens",
            )
        cached_tokens = sep_cached + gross_cached
        last_usage = record.get("last_usage") if isinstance(record.get("last_usage"), dict) else {}
        net_semantics = (
            any(key in totals for key in sep_cache_keys)
            or bool(totals.get("_input_excludes_cache"))
            or record.get("input_excludes_cache") is True
            or last_usage.get("_input_excludes_cache") is True
            or cached_tokens > raw_input
        )
        total_input = (raw_input + cached_tokens) if net_semantics else raw_input
        output_tokens = total("output_tokens", "outputTokens")
        if not output_tokens:
            output_tokens = total("completion_tokens") or total("output")
        turns = int(record.get("turns", 0) or 0)
        rows.append({
            "main_cli": record.get("main_cli"),
            "main_session_id": record.get("main_session_id"),
            "worker": record.get("worker"),
            "mode": record.get("mode"),
            "project_root": record.get("project_root"),
            "turns": turns,
            "input_tokens": total_input,
            "cached_input_tokens": cached_tokens,
            "output_tokens": output_tokens,
            "cache_hit_ratio": round(cached_tokens / total_input, 4) if total_input else 0.0,
            "input_tokens_per_turn": round(total_input / turns, 2) if turns else 0.0,
            "last_used_at": record.get("last_used_at"),
        })
    return rows


def _usage_totals(existing: Any, usage: Any) -> dict[str, int | float]:
    totals: dict[str, int | float] = {}
    if isinstance(existing, dict):
        for name, value in existing.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[str(name)] = value
    if isinstance(usage, dict):
        def walk(prefix: str, node: Any) -> None:
            if isinstance(node, dict):
                for name, value in node.items():
                    key = f"{prefix}.{name}" if prefix else str(name)
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, (int, float)):
                        totals[key] = totals.get(key, 0) + value
                    elif isinstance(value, dict):
                        walk(key, value)

        walk("", usage)
    return totals


def update_success(
    key: str,
    scope: dict[str, Any],
    session_id: str,
    *,
    usage: dict[str, Any] | None = None,
    rebuilt_reason: str | None = None,
    task_id: str | None = None,
    clear_task_id: bool = False,
    task_indexed: bool = False,
    context_tokens: int | None = None,
) -> dict[str, Any]:
    validate_session_id(session_id)
    normalized_task_id = normalize_task_id(task_id)
    now = _now()
    with _store_lock():
        data = _load_store()
        existing = data["bindings"].get(key)
        if not isinstance(existing, dict):
            existing = {}
        session_changed = bool(
            (existing.get("session_id") and existing.get("session_id") != session_id)
            or rebuilt_reason
        )
        if normalized_task_id is not None:
            last_task_id = normalized_task_id
        elif clear_task_id:
            last_task_id = None
        else:
            last_task_id = existing.get("last_task_id")
        record = {
            **scope,
            "session_id": session_id,
            "status": "active",
            "created_at": existing.get("created_at") or _iso(now),
            "last_used_at": _iso(now),
            "last_used_ts": now,
            "turns": int(existing.get("turns", 0)) + 1,
            "last_usage": usage if isinstance(usage, dict) else (None if session_changed else existing.get("last_usage")),
            "input_excludes_cache": bool(
                (not session_changed and existing.get("input_excludes_cache"))
                or (isinstance(usage, dict) and usage.get("_input_excludes_cache") is True)
            ),
            "context_tokens": context_tokens if context_tokens is not None else (None if session_changed else existing.get("context_tokens")),
            "usage_totals": _usage_totals(existing.get("usage_totals"), usage),
            "last_task_id": last_task_id,
            "task_indexed": task_indexed,
            "last_rebuilt_reason": rebuilt_reason or existing.get("last_rebuilt_reason"),
            "last_error": None,
        }
        data["bindings"][key] = record
        _save_store(data)
    return record


def remember_session(
    key: str,
    scope: dict[str, Any],
    session_id: str,
    *,
    error: str | None = None,
    rebuilt_reason: str | None = None,
    task_id: str | None = None,
    clear_task_id: bool = False,
    task_indexed: bool = False,
) -> dict[str, Any]:
    """Persist a known CLI session id even when the turn timed out or failed.

    The next dispatch for the same key resumes the same native session instead
    of starting over with a fresh terminal/session id.
    """
    validate_session_id(session_id)
    normalized_task_id = normalize_task_id(task_id)
    now = _now()
    with _store_lock():
        data = _load_store()
        existing = data["bindings"].get(key)
        if not isinstance(existing, dict):
            existing = {}
        session_changed = bool(
            (existing.get("session_id") and existing.get("session_id") != session_id)
            or rebuilt_reason
        )
        if normalized_task_id is not None:
            last_task_id = normalized_task_id
        elif clear_task_id:
            last_task_id = None
        else:
            last_task_id = existing.get("last_task_id")
        record = {
            **scope,
            "session_id": session_id,
            "status": "active",
            "created_at": existing.get("created_at") or _iso(now),
            "last_used_at": _iso(now),
            "last_used_ts": now,
            "turns": int(existing.get("turns", 0)),
            "last_usage": None if session_changed else existing.get("last_usage"),
            "context_tokens": None if session_changed else existing.get("context_tokens"),
            "usage_totals": existing.get("usage_totals") or {},
            "last_task_id": last_task_id,
            "task_indexed": task_indexed,
            "last_rebuilt_reason": rebuilt_reason or existing.get("last_rebuilt_reason"),
            "last_error": str(error)[:500] if error else existing.get("last_error"),
        }
        data["bindings"][key] = record
        _save_store(data)
    return record


def mark_invalid(key: str, reason: str, *, rebuilt_reason: str | None = None) -> None:
    now = _now()
    with _store_lock():
        data = _load_store()
        record = data["bindings"].get(key)
        if not isinstance(record, dict):
            return
        record["status"] = "invalid"
        record["session_id"] = None
        record["last_error"] = str(reason)[:500]
        if rebuilt_reason:
            record["last_rebuilt_reason"] = rebuilt_reason
            record["last_usage"] = None
        record["last_used_at"] = _iso(now)
        record["last_used_ts"] = now
        data["bindings"][key] = record
        _save_store(data)


def _task_sessions_path() -> Path:
    override = os.environ.get("COWORK_TASK_SESSIONS_FILE")
    if override:
        return _check_path(Path(override).expanduser().absolute())
    return _check_path(Path(TASK_SESSIONS_FILE))


@contextmanager
def _task_store_lock() -> Iterator[Path]:
    target = _task_sessions_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(target.with_suffix(target.suffix + ".lock"))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield target
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _task_key(row: dict[str, Any]) -> str:
    return json.dumps([row.get(key) for key in ("task_id", "worker", "mode", "project_root")],
                      ensure_ascii=False, separators=(",", ":"))


def _canonical_cwd(cwd: str) -> str:
    return str(Path(cwd).expanduser().resolve())


def _read_task_sessions(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError(f"任务会话索引无法读取: {path}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
        raise ValueError(f"任务会话索引格式无效: {path}")
    rows = data["tasks"]
    if any(not isinstance(row, dict) for row in rows.values()):
        raise ValueError(f"任务会话记录格式无效: {path}")
    if data.get("schema_version") == 2:
        return rows
    if data.get("schema_version", 1) != 1:
        raise ValueError(f"不支持的任务会话索引版本: {data.get('schema_version')}")
    migrated = {}
    for task_id, old in rows.items():
        worker = old.get("member") or old.get("worker")
        cwd = old.get("cwd")
        # Version 1 was written by visible terminals. Codex did not pass
        # a sandbox flag there, so its historical permissions are unverified.
        protocol = old.get("protocol")
        mode = "terminal-default" if protocol in ("codex", "deepseek") else worker_mode(worker, {})
        worker_member = protocol if protocol in ("codex", "claude", "deepseek") else worker
        row = {
            "model": None, "effort": None, "last_error": None, "attempts": [],
            **old, "task_id": task_id, "worker": worker, "worker_member": worker_member,
            "mode": mode,
            "project_root": resolve_project_root(cwd) if cwd else None,
            "cwd": _canonical_cwd(cwd) if cwd else None,
        }
        migrated[_task_key(row)] = row
    return migrated


def _write_task_sessions(path: Path, rows: dict[str, dict[str, Any]]) -> None:
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".task-sessions-", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump({"schema_version": 2, "tasks": rows}, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def get_task_session(
    task_id: Any, *, worker: str | None = None, mode: str | None = None,
    project_root: str | None = None,
) -> dict[str, Any] | None:
    normalized = normalize_task_id(task_id)
    if normalized is None:
        return None
    rows = list_task_sessions(task_id=normalized, worker=worker, mode=mode, project_root=project_root)
    return rows[0] if rows else None


def select_task_session(
    task_id: str, *, worker: str, worker_member: str, protocol: str, mode: str, cwd: str,
    model: str | None, effort: str | None, keep_terminal_route: bool = False,
) -> dict[str, Any] | None:
    """Resolve the unique current session for this worker and validate its dispatch scope."""
    rows = list_task_sessions(task_id=task_id, worker=worker)
    if not rows:
        return None
    root, directory = resolve_project_root(cwd), _canonical_cwd(cwd)
    matches = [row for row in rows if row.get("mode") == mode and row.get("project_root") == root]
    hint = "；如需另起，请传 fresh_session=True"
    if len(matches) > 1:
        ids = ", ".join(str(row.get("session_id")) for row in matches)
        raise ValueError(f"任务 {task_id} 的 {worker} 有多个会话候选: {ids}{hint}")
    if not matches:
        scopes = ", ".join(f"{row.get('mode')}@{row.get('project_root')}" for row in rows)
        raise ValueError(f"任务 {task_id} 的 {worker} mode/project_root 不匹配: 请求 {mode}@{root}，已有 {scopes}{hint}")
    record = matches[0]
    expected = {"protocol": protocol, "worker_member": worker_member, "cwd": directory}
    if not keep_terminal_route:
        expected.update(model=model, effort=effort)
    for field, value in expected.items():
        if record.get(field) != value:
            raise ValueError(
                f"任务 {task_id} 的 {worker} {field} 不匹配: "
                f"会话={record.get(field)!r}，请求={value!r}{hint}"
            )
    if record.get("status") == "invalid" or not is_valid_session_id(record.get("session_id")):
        raise ValueError(f"任务 {task_id} 的 {worker} 会话已失效: {record.get('last_error') or '无有效 ID'}{hint}")
    return record


def _dispatch_lock_path(protocol: str, session_id: str) -> Path:
    base = _task_sessions_path().parent / "locks"
    digest = hashlib.sha256(f"{protocol}:{session_id}".encode()).hexdigest()[:32]
    return base / f"session-{digest}.lock"


def _task_dispatch_lock_path(task_id: str, worker: str) -> Path:
    material = json.dumps([task_id, worker], ensure_ascii=False).encode()
    digest = hashlib.sha256(material).hexdigest()[:32]
    return _dispatch_lock_path("task", digest)


def task_dispatch_lock(task_id: str | None, worker: str):
    """Serialize selection and publication, including a task's first dispatch."""
    if task_id is None:
        return nullcontext()
    material = json.dumps([task_id, worker], ensure_ascii=False).encode()
    digest = hashlib.sha256(material).hexdigest()[:32]
    return dispatch_session_lock("task", digest, task_id=task_id, member=worker)


def record_task_session(
    task_id: Any,
    *,
    member: str,
    protocol: str,
    session_id: str,
    session_file: str | None = None,
    worker: str | None = None,
    worker_member: str | None = None,
    mode: str | None = None,
    owner_main: tuple[str, str] | None = None,
    usage: dict[str, Any] | None = None,
    cwd: str | None = None,
    status: str = "active",
    model: str | None = None,
    effort: str | None = None,
    prompt_chars: int | None = None,
    context_tokens: int | None = None,
    error: str | None = None,
    note: str | None = None,
    terminal_id: str | None = None,
    macos_window_id: str | None = None,
    tty: str | None = None,
    term_session_id: str | None = None,
) -> dict[str, Any]:
    normalized = normalize_task_id(task_id)
    if normalized is None:
        raise ValueError("task_id 不能为空")
    validate_session_id(session_id)
    now = _now()
    worker = worker or member
    scope = {
        "task_id": normalized, "worker": worker, "worker_member": worker_member or member,
        "mode": mode or worker_mode(worker, {}),
        "project_root": resolve_project_root(cwd) if cwd else None,
        "cwd": _canonical_cwd(cwd) if cwd else None,
    }
    key = _task_key(scope)
    owner = dict(zip(("main_cli", "main_session_id"), owner_main)) if owner_main else None
    with _task_store_lock() as path:
        rows = _read_task_sessions(path)
        existing = rows.get(key, {})
        same_session = existing.get("session_id") == session_id
        previous = existing if same_session else {}
        owner = owner or previous.get("owner_main")
        attempts = list(existing.get("attempts") or []) if isinstance(existing.get("attempts"), list) else []
        attempts.append({
            "at": _iso(now),
            "status": status,
            "session_id": session_id,
            "model": model,
            "effort": effort,
            "prompt_chars": prompt_chars,
            "context_tokens": context_tokens,
            "error": error[:500] if isinstance(error, str) and error else None,
            "note": note,
            "owner_main": owner,
        })
        attempts = attempts[-50:]
        record = {
            **scope,
            "member": member,
            "protocol": protocol,
            "session_id": session_id,
            "session_file": session_file or previous.get("session_file"),
            "owner_main": owner,
            "last_usage": usage if usage is not None else previous.get("last_usage"),
            "model": model,
            "effort": effort,
            "status": status,
            "prompt_chars": prompt_chars,
            "context_tokens": context_tokens if context_tokens is not None else previous.get("context_tokens"),
            "last_error": error[:500] if isinstance(error, str) and error else None,
            "last_note": note,
            "attempt_count": int(existing.get("attempt_count", 0)) + 1,
            "attempts": attempts,
            "terminal_id": terminal_id,
            "macos_window_id": macos_window_id,
            "tty": tty,
            "term_session_id": term_session_id,
            "created_at": existing.get("created_at") or _iso(now),
            "created_ts": existing.get("created_ts") or now,
            "updated_at": _iso(now),
            "updated_ts": now,
        }
        rows[key] = record
        _write_task_sessions(path, rows)
    return record


def list_task_sessions(
    *, task_id: Any = None, worker: str | None = None, mode: str | None = None,
    project_root: str | None = None,
) -> list[dict[str, Any]]:
    filters = {"task_id": normalize_task_id(task_id), "worker": worker, "mode": mode, "project_root": project_root}
    with _task_store_lock() as path:
        rows = _read_task_sessions(path)
    matching = [
        row for row in rows.values()
        if all(value is None or row.get(field) == value for field, value in filters.items())
    ]
    return sorted(matching, key=lambda row: row.get("updated_ts") or 0, reverse=True)


def _task_brief_title(task_id: str) -> str | None:
    if not task_id or Path(task_id).name != task_id or task_id in (".", ".."):
        return None
    try:
        tasks_dir = config.ROOT.resolve() / "tasks"
        brief = (tasks_dir / task_id / "brief.md").resolve()
        if not brief.is_relative_to(tasks_dir) or not brief.is_file():
            return None
        first_line = None
        with brief.open(encoding="utf-8-sig") as handle:
            for line in handle:
                first_line = first_line or line.strip()
                heading = re.match(r"^ {0,3}#{1,6}[ \t]+(.+)", line)
                if heading:
                    title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip()
                    if title:
                        return title
        return first_line or None
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None


def _task_query_date(value: str | None, option: str) -> date | None:
    if value is None:
        return None
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ValueError(f"{option} 日期无效: {value!r}，请输入 YYYY-MM-DD")


def search_task_sessions(
    *, task_id: str | None = None, search: str | None = None,
    since: str | None = None, until: str | None = None, limit: int | None = None,
) -> list[dict[str, Any]]:
    """Read the published task index without creating a lock file or directory."""
    task_id = normalize_task_id(task_id)
    start = _task_query_date(since, "--since")
    end = _task_query_date(until, "--until")
    if start and end and start > end:
        raise ValueError("--since 日期不能晚于 --until")
    if limit is not None and limit <= 0:
        raise ValueError("--limit 必须是正整数")
    term = (search or "").strip().casefold()
    timezone = ZoneInfo("Asia/Shanghai") if start or end else None
    rows = _read_task_sessions(_task_sessions_path())
    titles: dict[str, str | None] = {}
    matches = []
    for row in sorted(rows.values(), key=lambda row: row.get("updated_ts") or 0, reverse=True):
        row_id = row.get("task_id") or ""
        if task_id is not None and row_id != task_id:
            continue
        if timezone is not None:
            timestamp = row.get("updated_ts")
            if not isinstance(timestamp, (int, float)):
                continue
            updated = datetime.fromtimestamp(timestamp, timezone).date()
            if (start and updated < start) or (end and updated > end):
                continue
        if row_id not in titles:
            titles[row_id] = _task_brief_title(row_id)
        title = titles[row_id]
        if term and term not in row_id.casefold() and term not in (title or "").casefold():
            continue
        matches.append({**row, "task_title": title})
        if limit is not None and len(matches) == limit:
            break
    return matches


def prune_task_sessions(max_age_days: int | None = None) -> int:
    if max_age_days is None:
        raw = os.environ.get("COWORK_TASK_SESSION_TTL_DAYS", "30")
        try:
            max_age_days = int(raw.strip())
        except ValueError:
            max_age_days = 30
    if max_age_days is None or max_age_days <= 0:
        return 0
    cutoff = _now() - max_age_days * 86400
    with _task_store_lock() as path:
        rows = _read_task_sessions(path)
        kept = {
            key: row for key, row in rows.items()
            if isinstance(row.get("updated_ts"), (int, float)) and row["updated_ts"] >= cutoff
        }
        removed = len(rows) - len(kept)
        if removed:
            _write_task_sessions(path, kept)
    return removed


def delete_task_session(task_id: Any) -> bool:
    normalized = normalize_task_id(task_id)
    if normalized is None:
        return False
    with _task_store_lock() as path:
        rows = _read_task_sessions(path)
        kept = {key: row for key, row in rows.items() if row.get("task_id") != normalized}
        if len(kept) == len(rows):
            return False
        _write_task_sessions(path, kept)
    return True


@contextmanager
def dispatch_session_lock(
    protocol: str,
    session_id: str,
    *,
    task_id: str | None = None,
    member: str | None = None,
) -> Iterator[Path]:
    """Non-blocking exclusive lock on a worker session to prevent dual writers."""
    if not isinstance(protocol, str) or not protocol.strip():
        raise ValueError("protocol 必须是非空字符串")
    validate_session_id(session_id)
    base = _task_sessions_path().parent / "locks"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(_dispatch_lock_path(protocol, session_id))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            holder = ""
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 4096).decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
                if isinstance(data, dict):
                    holder = (
                        f"（pid={data.get('pid')} member={data.get('member')} "
                        f"task_id={data.get('task_id')}）"
                    )
            except (OSError, ValueError, UnicodeError):
                pass
            raise ValueError(f"会话 {session_id} 正被另一派单占用{holder}") from exc
        try:
            payload = json.dumps({
                "pid": os.getpid(),
                "protocol": protocol,
                "session_id": session_id,
                "task_id": task_id,
                "member": member,
                "acquired_at": _iso(),
            }, ensure_ascii=False)
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
            yield lock_path
        finally:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _lock_file_held(path: Path) -> bool:
    """Probe an existing lock file without creating one."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def has_active_dispatch_lock(
    *, task_id: Any = None, worker: str | None = None, session_id: Any = None,
) -> bool:
    """Read-only probe for a held task lock or session lock matching this attempt."""
    try:
        locks_dir = _check_path(_task_sessions_path().parent / "locks")
    except (OSError, ValueError):
        return False
    if not locks_dir.is_dir() or locks_dir.is_symlink():
        return False
    candidates: list[Path] = []
    if isinstance(task_id, str) and task_id and isinstance(worker, str) and worker:
        candidates.append(_task_dispatch_lock_path(task_id, worker))
    if isinstance(session_id, str) and session_id and is_valid_session_id(session_id):
        for protocol in (*SUPPORTED_PROTOCOLS, "deepseek"):
            candidates.append(_dispatch_lock_path(protocol, session_id))
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            checked = _check_path(path)
        except ValueError:
            continue
        if _lock_file_held(checked):
            return True
    if isinstance(session_id, str) and session_id:
        # Fallback for lock files written under an arbitrary protocol name.
        try:
            entries = list(locks_dir.glob("*.lock"))
        except OSError:
            entries = []
        for path in entries:
            if str(path) in seen or path.is_symlink() or not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("protocol") == "task":
                continue
            if payload.get("session_id") != session_id:
                continue
            if _lock_file_held(path):
                return True
    return False


def cleanup_stale_lock_files(dry_run: bool = False) -> int:
    """Remove unlocked session lock files older than 60s without touching active locks."""
    candidates: list[Path] = []
    seen_dirs: set[str] = set()
    for base in (
        _bindings_path().parent / "locks",
        _task_sessions_path().parent / "locks",
    ):
        try:
            key = str(base.resolve())
        except OSError:
            key = str(base)
        if key in seen_dirs or not base.is_dir() or base.is_symlink():
            continue
        seen_dirs.add(key)
        candidates.append(base)
    removed = 0
    now = _now()
    for locks_dir in candidates:
        try:
            entries = sorted(locks_dir.glob("*.lock"))
        except OSError:
            continue
        for path in entries:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                fd = os.open(str(path), os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            except OSError:
                continue
            should_delete = False
            locked = False
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except OSError:
                    continue
                try:
                    st = os.fstat(fd)
                    if stat.S_ISREG(st.st_mode) and now - st.st_mtime > 60:
                        should_delete = True
                except OSError:
                    should_delete = False
                if should_delete and not dry_run:
                    try:
                        current = os.stat(str(path), follow_symlinks=False)
                        same_file = (
                            stat.S_ISREG(current.st_mode)
                            and current.st_ino == st.st_ino
                            and current.st_dev == st.st_dev
                        )
                    except OSError:
                        same_file = False
                    if same_file:
                        try:
                            path.unlink()
                        except OSError:
                            should_delete = False
                    else:
                        should_delete = False
                if should_delete:
                    removed += 1
            finally:
                if locked:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                os.close(fd)
    return removed


def _find_session_id(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("thread_id", "session_id", "conversation_id"):
        value = obj.get(key)
        if is_valid_session_id(value):
            return value
    for key in ("thread", "conversation", "data"):
        nested = obj.get(key)
        if isinstance(nested, dict):
            for ident_key in ("id", "thread_id", "session_id"):
                value = nested.get(ident_key)
                if is_valid_session_id(value):
                    return value
    return None


def _find_usage(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        if any(key in obj for key in (
            "input_tokens", "output_tokens", "cached_input_tokens",
            "cache_read_input_tokens", "cache_read_tokens", "cache_creation_input_tokens",
        )):
            return obj
        for value in obj.values():
            found = _find_usage(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_usage(value)
            if found is not None:
                return found
    return None


def _parse_json_events(stdout_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in (stdout_text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def parse_deepseek_session_output(stdout: str | bytes | None) -> tuple[set[str], dict[str, Any]]:
    """Read identity and reported step usage from DeepSeek headless JSONL."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    ids = set()
    usage: dict[str, Any] = {}
    for event in _parse_json_events(stdout or ""):
        if event.get("type") in ("session", "final") and is_valid_session_id(event.get("sessionId")):
            ids.add(event["sessionId"])
        if event.get("type") != "status" or event.get("phase") != "step_end":
            continue
        sample = event.get("usage")
        if not isinstance(sample, dict):
            continue
        for key in ("inputTokens", "outputTokens", "totalTokens", "cacheReadTokens", "cacheWriteTokens", "reasoningTokens"):
            value = _nonneg_int(sample, key)
            if value is not None:
                usage[key] = usage.get(key, 0) + value
        context_tokens = explicit_context_tokens(sample)
        if context_tokens is not None:
            usage["contextTokens"] = context_tokens
    return ids, usage


def _sum_usage_dicts(usages: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not usages:
        return None
    if len(usages) == 1:
        return dict(usages[0])
    totals: dict[str, Any] = {}
    for usage in usages:
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                totals[key] = totals.get(key, 0) + value
    return totals or None


def _codex_turn_usage(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Accumulate multi-turn Codex usage while preserving single-event payloads."""
    turn_usages: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "turn.completed":
            continue
        raw = event.get("usage")
        usage = raw if isinstance(raw, dict) and raw else _find_usage(event)
        if isinstance(usage, dict) and usage:
            turn_usages.append(usage)
    if turn_usages:
        return _sum_usage_dicts(turn_usages)
    other_usages: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in events:
        usage = _find_usage(event)
        if not isinstance(usage, dict) or not usage:
            continue
        signature = json.dumps(usage, sort_keys=True, ensure_ascii=False, default=str)
        if signature in seen:
            continue
        seen.add(signature)
        other_usages.append(usage)
    return _sum_usage_dicts(other_usages)


def parse_codex_output(stdout_text: str, output_file: str | None = None) -> dict[str, Any]:
    events = _parse_json_events(stdout_text)
    session_id = None
    usage = _codex_turn_usage(events)
    texts: list[str] = []
    for event in events:
        session_id = session_id or _find_session_id(event)
        item = event.get("item")
        if isinstance(item, dict):
            if item.get("type") in ("agent_message", "assistant_message", "message"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text)
        if event.get("type") in ("final", "result", "response.completed"):
            for key in ("text", "result", "message"):
                value = event.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(value)
                    break
    file_text = ""
    if isinstance(output_file, str) and output_file:
        try:
            target = Path(output_file)
            if target.is_file() and not target.is_symlink():
                file_text = target.read_text(encoding="utf-8").strip()
        except OSError:
            file_text = ""
    text = file_text or (texts[-1].strip() if texts else "")
    if not text and not events:
        text = (stdout_text or "").strip()
    return {"session_id": session_id, "text": text, "usage": usage}


def parse_claude_output(stdout_text: str, session_id_hint: str | None = None) -> dict[str, Any]:
    stripped = (stdout_text or "").strip()
    data: Any = None
    if stripped:
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            for line in reversed(stripped.splitlines()):
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    data = obj
                    break
    text = ""
    session_id = session_id_hint
    usage = None
    if isinstance(data, dict):
        for key in ("result", "text", "message", "content"):
            value = data.get(key)
            if isinstance(value, str):
                text = value
                break
        parsed_sid = data.get("session_id")
        if is_valid_session_id(parsed_sid):
            session_id = parsed_sid
        usage = _find_usage(data)
    if not text:
        text = stripped
    error = text if isinstance(data, dict) and data.get("is_error") else None
    return {"session_id": session_id, "text": text, "usage": usage, "error": error}


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "\n".join(parts)
    return ""


def pi_usage(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    found = False
    for message in messages:
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        for source, target in (
            ("input", "input_tokens"),
            ("cacheRead", "cached_input_tokens"),
            ("output", "output_tokens"),
        ):
            value = usage.get(source, usage.get(target))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[target] += value
                found = True
    if not found:
        return None
    return {**totals, "_input_excludes_cache": True}


def pi_context_tokens(messages: list[dict[str, Any]]) -> int | None:
    # Pi 1.7 compaction uses totalTokens, or the sum of the four disjoint
    # counters from the latest assistant response with usage.
    for message in reversed(messages):
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        tokens = _nonneg_int(usage, "totalTokens", "total_tokens") or sum(
            _nonneg_int(usage, *keys) or 0 for keys in (
                ("input", "input_tokens"), ("output", "output_tokens"),
                ("cacheRead", "cached_input_tokens"), ("cacheWrite", "cache_write_input_tokens"),
            )
        )
        if tokens:
            return tokens
    return None


def parse_pi_output(stdout_text: str, session_id_hint: str | None = None) -> dict[str, Any]:
    events = _parse_json_events(stdout_text)
    session_id = session_id_hint
    current_messages: list[dict[str, Any]] = []
    agent_end_messages: list[dict[str, Any]] = []
    for event in events:
        kind = event.get("type")
        if kind == "session":
            value = event.get("id")
            if is_valid_session_id(value):
                session_id = value
        elif kind == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                current_messages.append(message)
        elif kind == "agent_end":
            messages = event.get("messages")
            if isinstance(messages, list):
                agent_end_messages = [
                    item for item in messages
                    if isinstance(item, dict) and item.get("role") == "assistant"
                ]
    assistant_messages = current_messages or agent_end_messages
    text = ""
    for message in reversed(assistant_messages):
        candidate = _message_text(message).strip()
        if candidate:
            text = candidate
            break
    if not assistant_messages and not events:
        text = (stdout_text or "").strip()
    usage = pi_usage(current_messages) if current_messages else pi_usage(agent_end_messages[-1:])
    return {
        "session_id": session_id, "text": text, "usage": usage,
        "context_tokens": pi_context_tokens(assistant_messages),
        "error": next((
            str(message.get("errorMessage") or message["stopReason"])
            for message in assistant_messages[-1:]
            if message.get("stopReason") in ("error", "aborted")
        ), None),
    }


def parse_agy_output(stdout_text: str, session_id_hint: str | None = None) -> dict[str, Any]:
    stripped = (stdout_text or "").strip()
    data: Any = None
    if stripped:
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            for line in reversed(stripped.splitlines()):
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and (
                    "conversation_id" in obj or "response" in obj or "status" in obj
                ):
                    data = obj
                    break
    text = ""
    session_id = session_id_hint
    usage = None
    if isinstance(data, dict):
        response = data.get("response")
        if isinstance(response, str):
            text = response.strip()
        parsed_sid = data.get("conversation_id")
        if is_valid_session_id(parsed_sid):
            session_id = parsed_sid
        usage = _find_usage(data)
    elif stripped:
        text = stripped
    error = None
    if isinstance(data, dict) and str(data.get("status")).lower() in ("error", "failed", "failure"):
        error = str(data.get("error") or text or data["status"])
    if isinstance(data, dict) and error is None:
        denied = data.get("denied_actions")
        if isinstance(denied, list) and denied and not text:
            labels: list[str] = []
            for item in denied:
                if isinstance(item, dict):
                    label = item.get("display_name") or item.get("action")
                    if label:
                        labels.append(str(label))
                elif item is not None:
                    labels.append(str(item))
            if not labels:
                labels.append("unknown")
            error = f"AGY 权限拒绝导致无输出中止: {', '.join(labels)}"
    return {"session_id": session_id, "text": text, "usage": usage, "error": error}


def parse_quick_output(stdout_text: str, session_id_hint: str | None = None) -> dict[str, Any]:
    data: Any = None
    for line in (stdout_text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and ("status" in obj or "ok" in obj):
            data = obj
    session_id = session_id_hint
    text = ""
    error = None
    if isinstance(data, dict):
        parsed_sid = data.get("conversation_id")
        if is_valid_session_id(parsed_sid):
            session_id = parsed_sid
        raw_text = data.get("text")
        if isinstance(raw_text, str):
            text = raw_text.strip()
        status = data.get("status")
        status_text = status.strip() if isinstance(status, str) else ""
        detail = data.get("error")
        detail_text = detail.strip() if isinstance(detail, str) else ""
        if data.get("ok") is True and status == "ok":
            error = None
        elif status_text and detail_text:
            error = f"{status_text}: {detail_text}"
        elif detail_text:
            error = detail_text
        elif status_text:
            error = status_text
        else:
            error = "quick CLI 返回失败"
    else:
        error = "quick CLI 未返回有效 JSON 结果"
    return {"session_id": session_id, "text": text, "usage": None, "error": error}


def _grok_usage(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    usage: dict[str, Any] = {}
    for target, keys in (
        ("input_tokens", ("input_tokens", "inputTokens")),
        ("output_tokens", ("output_tokens", "outputTokens")),
        ("cache_read_input_tokens", ("cache_read_input_tokens", "cacheReadTokens")),
    ):
        value = _nonneg_int(raw, *keys)
        if value is not None:
            usage[target] = value
    if not usage:
        return None
    usage["_input_excludes_cache"] = True
    return usage


def _grok_error_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("message", "error", "detail", "text", "result"):
            text = _grok_error_text(value.get(key))
            if text:
                return text
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        parts = [_grok_error_text(item) for item in value]
        return "; ".join(part for part in parts if part)
    return ""


def _grok_assistant_text(event: dict[str, Any]) -> str:
    message = event.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                block.get("text").strip()
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and block.get("text").strip()
            ]
            return "\n".join(parts)
    text = event.get("text")
    return text.strip() if isinstance(text, str) else ""


def parse_grok_output(stdout_text: str, session_id_hint: str | None = None) -> dict[str, Any]:
    stripped = (stdout_text or "").strip()
    events: list[dict[str, Any]] = []
    if stripped:
        try:
            whole = json.loads(stripped)
        except json.JSONDecodeError:
            whole = None
        if isinstance(whole, dict):
            events.append(whole)
        elif isinstance(whole, list):
            events.extend(item for item in whole if isinstance(item, dict))
        else:
            for line in stripped.splitlines():
                candidate = line.strip()
                if not candidate.startswith("{"):
                    continue
                try:
                    obj = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    events.append(obj)

    session_id = session_id_hint
    last_result: dict[str, Any] | None = None
    last_assistant: dict[str, Any] | None = None
    last_result_usage: dict[str, Any] | None = None
    fallback_usages: list[dict[str, Any]] = []
    fallback_by_msg_id: dict[str, int] = {}
    seen_event_sigs: set[str] = set()
    error = None
    for event in events:
        for key in ("session_id", "sessionId"):
            parsed_sid = event.get(key)
            if is_valid_session_id(parsed_sid):
                session_id = parsed_sid
                break
        kind = event.get("type")
        if kind == "result":
            last_result = event
        elif kind == "assistant":
            last_assistant = event
        event_usage = _grok_usage(event.get("usage"))
        if event_usage is not None:
            if kind == "result":
                last_result_usage = event_usage
            else:
                event_sig = json.dumps(event, sort_keys=True, ensure_ascii=False, default=str)
                if event_sig not in seen_event_sigs:
                    seen_event_sigs.add(event_sig)
                    msg_obj = event.get("message") if isinstance(event.get("message"), dict) else {}
                    raw_msg_id = (
                        event.get("message_id")
                        or msg_obj.get("id")
                        or event.get("id")
                        or event.get("uuid")
                    )
                    msg_id = raw_msg_id.strip() if isinstance(raw_msg_id, str) and raw_msg_id.strip() else None
                    if msg_id is not None and msg_id in fallback_by_msg_id:
                        fallback_usages[fallback_by_msg_id[msg_id]] = event_usage
                    else:
                        if msg_id is not None:
                            fallback_by_msg_id[msg_id] = len(fallback_usages)
                        fallback_usages.append(event_usage)
        if error is None and (kind == "error" or event.get("is_error") is True):
            detail = (
                event.get("error")
                or event.get("message")
                or event.get("result")
                or event.get("text")
                or event.get("detail")
            )
            detail_text = _grok_error_text(detail)
            subtype = event.get("subtype")
            if not detail_text:
                detail_text = f"is_error ({subtype})" if subtype else "grok CLI 返回错误"
            error = detail_text

    if last_result_usage is not None:
        usage: dict[str, Any] | None = last_result_usage
    elif not fallback_usages:
        usage = None
    elif len(fallback_usages) == 1:
        usage = dict(fallback_usages[0])
    else:
        merged_usage: dict[str, Any] = {}
        for item in fallback_usages:
            for field in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
                if field in item:
                    merged_usage[field] = merged_usage.get(field, 0) + item[field]
        merged_usage["_input_excludes_cache"] = True
        usage = merged_usage

    text = ""
    if last_result is not None:
        for key in ("result", "text"):
            value = last_result.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
    if not text and last_assistant is not None:
        text = _grok_assistant_text(last_assistant)
    if not text:
        for event in reversed(events):
            for key in ("result", "text"):
                value = event.get(key)
                if isinstance(value, str) and value.strip():
                    text = value.strip()
                    break
            if text:
                break
            candidate = _grok_assistant_text(event)
            if candidate:
                text = candidate
                break
    return {"session_id": session_id, "text": text, "usage": usage, "error": error}


def parse_stream_json_output(
    stdout_text: str,
    session_id_hint: str | None = None,
    *,
    member_label: str = "cli",
) -> dict[str, Any]:
    parsed = parse_grok_output(stdout_text, session_id_hint=session_id_hint)
    if parsed.get("error") == "grok CLI 返回错误" and member_label != "grok":
        parsed["error"] = f"{member_label} CLI 返回错误"
    if not parsed.get("text"):
        stripped = (stdout_text or "").strip()
        if stripped and not stripped.startswith("{"):
            parsed["text"] = stripped
    return parsed


def is_resume_failure(returncode: int, stdout: str | None, stderr: str | None) -> bool:
    if returncode == 0:
        return False
    combined = ((stdout or "") + "\n" + (stderr or "")).lower()
    if any(pattern in combined for pattern in _RESUME_FAILURE_PATTERNS):
        return True
    return bool(_RESUME_FAILURE_RE.search(combined))
