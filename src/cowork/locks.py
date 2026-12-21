"""[DEPRECATED] 历史兼容层：原用于 Gemini Web A/B 池原子目录锁（已停用，仅在显式配置 pools 时生效）。"""

from __future__ import annotations

import json
import fcntl
from contextlib import contextmanager, nullcontext
import os
import time
from pathlib import Path
from typing import Any

from .config import POOL_LOCKS_DIR, load_team


def _is_pid_alive(pid: Any) -> bool | None:
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return None


def _valid_pools(team: dict[str, Any] | None = None) -> tuple[str, ...]:
    data = load_team() if team is None else team
    pools = data.get("pools") or ()
    return tuple(str(p) for p in pools)


def _lock_path(pool: str, locks_dir: Path = POOL_LOCKS_DIR, team: dict[str, Any] | None = None) -> Path:
    allowed = _valid_pools(team)
    if pool not in allowed:
        raise ValueError(f"unknown pool {pool!r}; allowed: {list(allowed)}")
    return locks_dir / pool


@contextmanager
def _pool_guard(locks_dir: Path):
    locks_dir.mkdir(parents=True, exist_ok=True)
    with (locks_dir / ".pool.lock").open("a") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(guard.fileno(), fcntl.LOCK_UN)


def acquire_lock(
    pool: str,
    owner: str,
    task_id: str,
    *,
    dry_run: bool = False,
    locks_dir: Path = POOL_LOCKS_DIR,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not owner or not owner.strip():
        raise ValueError("lock owner must be nonempty")
    if not task_id or not task_id.strip():
        raise ValueError("task_id must be nonempty")
    target = _lock_path(pool, locks_dir=locks_dir, team=team)
    if dry_run:
        try:
            target.lstat()
        except FileNotFoundError:
            return {"ok": True, "pool": pool, "locked": False, "path": str(target),
                    "dry_run": True, "would_acquire": True}
        return {**_acquire_conflict(pool, target), "dry_run": True, "would_acquire": False}

    with _pool_guard(locks_dir):
        try:
            os.mkdir(target)
        except FileExistsError:
            return _acquire_conflict(pool, target)
        meta = {
            "pool": pool,
            "owner": owner.strip(),
            "task_id": task_id.strip(),
            "pid": os.getpid(),
            "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        try:
            (target / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            (target / "meta.json").unlink(missing_ok=True)
            target.rmdir()
            return {"ok": False, "pool": pool, "locked": False, "reason": f"cannot write lock metadata: {exc}"}
        return {"ok": True, "pool": pool, "locked": True, "path": str(target), **meta}


def _acquire_conflict(pool: str, target: Path) -> dict[str, Any]:
    return {
        "ok": False,
        "pool": pool,
        "locked": True,
        "reason": f"pool {pool} is already locked",
        "holder": _read_meta(target),
    }


def release_lock(
    pool: str,
    *,
    owner: str | None = None,
    force: bool = False,
    reclaim_stale: bool = False,
    dry_run: bool = False,
    locks_dir: Path = POOL_LOCKS_DIR,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target = _lock_path(pool, locks_dir=locks_dir, team=team)
    with nullcontext() if dry_run else _pool_guard(locks_dir):
        if target.is_symlink():
            return {"ok": False, "pool": pool, "released": False, "reason": "lock path is a symlink"}
        if not target.exists():
            result = {"ok": True, "pool": pool, "released": False, "reason": "not locked"}
            if dry_run:
                result.update(dry_run=True, would_release=False, holder=None)
            return result
        meta = _read_meta(target)
        alive = _is_pid_alive(meta.get("pid") if meta else None)
        if reclaim_stale and not force and alive is not False:
            return {"ok": False, "pool": pool, "released": False, "reason": "cannot reclaim: process alive or liveness unknown; use --force to override", "holder": meta}
        if not force and not reclaim_stale and (not owner or not owner.strip()):
            result = {
                "ok": False,
                "pool": pool,
                "released": False,
                "reason": "owner is required to release an active lock (or pass --force / --reclaim-stale)",
                "holder": meta,
            }
            if dry_run:
                result.update(dry_run=True, would_release=False)
            return result
        if not force and not reclaim_stale and owner and meta and meta.get("owner") and meta["owner"] != owner.strip():
            result = {
                "ok": False,
                "pool": pool,
                "released": False,
                "reason": f"pool {pool} is owned by {meta['owner']}, not {owner.strip()}",
                "holder": meta,
            }
            if dry_run:
                result.update(dry_run=True, would_release=False)
            return result
        if dry_run:
            return {"ok": True, "pool": pool, "dry_run": True, "released": False,
                    "would_release": True, "holder": meta, "reclaimed_stale": reclaim_stale and alive is False}
        meta_file = target / "meta.json"
        if meta_file.exists():
            meta_file.unlink()
        target.rmdir()
        return {"ok": True, "pool": pool, "released": True, "previous_holder": meta, "reclaimed_stale": reclaim_stale and alive is False}


def list_locks(
    *,
    locks_dir: Path = POOL_LOCKS_DIR,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pools = {}
    for pool in _valid_pools(team):
        target = locks_dir / pool
        locked = target.is_dir()
        holder = _read_meta(target) if locked else None
        alive = _is_pid_alive(holder.get("pid") if holder else None) if locked else None
        pools[pool] = {
            "locked": locked,
            "path": str(target),
            "holder": holder,
            "pid_alive": alive,
            "stale": locked and alive is False,
        }
    return {"ok": True, "pools": pools}


def _read_meta(target: Path) -> dict[str, Any] | None:
    meta_file = target / "meta.json"
    if not meta_file.is_file():
        return None
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
