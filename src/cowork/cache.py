"""Content-addressed result cache for opt-in, cacheable dispatches."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from .config import STATE_DIR
from .taxonomy import TASK_SPECS, TaskKind

CACHE_DIR = STATE_DIR / "cache"
DEFAULT_TTL_DAYS = 7


def enabled(team: dict[str, Any] | None) -> bool:
    cfg = (team or {}).get("cache")
    if not isinstance(cfg, dict):
        return True
    return bool(cfg.get("enabled", True))


def ttl_days(team: dict[str, Any] | None) -> int:
    cfg = (team or {}).get("cache")
    if isinstance(cfg, dict) and isinstance(cfg.get("ttl_days"), int) and cfg["ttl_days"] > 0:
        return cfg["ttl_days"]
    return DEFAULT_TTL_DAYS


def cacheable_task_kind(task_kind: Any) -> bool:
    if not isinstance(task_kind, str):
        return False
    try:
        kind = TaskKind(task_kind)
    except ValueError:
        return False
    spec = TASK_SPECS.get(kind)
    return bool(spec and spec.contract.cacheable)


def make_key(
    *,
    member: str,
    model: str | None,
    effort: str | None,
    task_kind: str | None,
    task_profile: str | None,
    prompt: str,
    cwd: str,
    workspace_fingerprint: dict[str, Any] | None,
    task_id: str | None = None,
    session_state: str | None = None,
) -> str:
    payload = json.dumps(
        {
            "member": member,
            "model": model,
            "effort": effort,
            "task_kind": task_kind,
            "task_profile": task_profile,
            "task_id": task_id,
            "session_state": session_state,
            "prompt": prompt,
            "cwd": cwd,
            "workspace_fingerprint": workspace_fingerprint,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_path(path: Path) -> Path:
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor not in (Path("/var"), Path("/tmp")):
            raise ValueError(f"拒绝软链接缓存路径: {cursor}")
    return path


def _entry_path(key: str) -> Path:
    if (
        not isinstance(key, str)
        or len(key) != 64
        or any(char not in "0123456789abcdef" for char in key)
    ):
        raise ValueError(f"无效缓存键: {key!r}")
    return _check_path(Path(CACHE_DIR) / f"{key}.json")


def lookup(key: str, team: dict[str, Any] | None = None, *, now: float | None = None) -> dict[str, Any] | None:
    if not enabled(team):
        return None
    path = _entry_path(key)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(entry, dict):
        return None
    expires_at = entry.get("expires_at")
    current = time.time() if now is None else now
    if not isinstance(expires_at, (int, float)) or expires_at <= current:
        return None
    text = entry.get("text")
    if not isinstance(text, str):
        return None
    return {
        "text": text,
        "created_at": entry.get("created_at"),
        "expires_at": expires_at,
        "meta": entry.get("meta") if isinstance(entry.get("meta"), dict) else {},
    }


def store(
    key: str,
    *,
    text: str,
    member: str,
    model: str | None,
    effort: str | None,
    task_kind: str | None,
    task_profile: str | None,
    team: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    if not enabled(team):
        raise ValueError("缓存未启用")
    if not isinstance(text, str) or not text:
        raise ValueError("缓存内容必须是非空字符串")
    path = _entry_path(key)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    current = time.time() if now is None else now
    entry = {
        "created_at": current,
        "expires_at": current + ttl_days(team) * 86400,
        "text": text,
        "meta": {
            "member": member,
            "model": model,
            "effort": effort,
            "task_kind": task_kind,
            "task_profile": task_profile,
        },
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".cache-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(entry, handle, ensure_ascii=False, separators=(",", ":"))
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return entry
