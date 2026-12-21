"""Persistent member quota cooldowns used as dispatch hard gates."""
from __future__ import annotations

import fcntl
import errno
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, time
from pathlib import Path
from typing import Any, Iterator

from .config import STATE_DIR, load_team, resolve_member_id

COOLDOWN_FILE = STATE_DIR / "quota_cooldowns.json"


def _now(value: datetime | None) -> datetime:
    return value if value is not None else datetime.now().astimezone()


def _path(path: Path | None) -> Path:
    override = os.environ.get("COWORK_QUOTA_FILE")
    target = Path(override) if override else (Path(path) if path is not None else COOLDOWN_FILE)
    target = target.absolute()
    # Reject symlinks in every existing component, including parent directories.
    cursor = Path(target.anchor)
    for part in target.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            # macOS exposes /var as a system alias for /private/var.
            if cursor == Path("/var"):
                continue
            raise ValueError(f"拒绝软链接额度路径: {cursor}")
    return target


@contextmanager
def _locked(target: Path) -> Iterator[None]:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Recheck after mkdir, then open the lock without following its final component.
    target = _path(target)
    fd = os.open(str(target) + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def parse_reset_at(value: str, *, now: datetime | None = None) -> datetime:
    current = _now(now)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("reset_at 必须是 ISO-8601 或 HH:MM[:SS]")
    raw = value.strip()
    try:
        if len(raw) in (5, 8) and raw[2] == ":":
            parsed_time = time.fromisoformat(raw)
            result = datetime.combine(current.date(), parsed_time, tzinfo=current.tzinfo)
        else:
            result = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if result.tzinfo is None:
                result = result.replace(tzinfo=current.tzinfo)
    except ValueError as exc:
        raise ValueError(f"无效的重置时间: {value!r}") from exc
    if result <= current:
        raise ValueError("重置时间已过；如需次日请显式传入日期")
    return result


def _load(target: Path) -> dict[str, Any]:
    target = _path(target)
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return {}
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度文件: {target}") from exc
        raise
    if not isinstance(data, dict) or not isinstance(data.get("cooldowns", {}), dict):
        raise ValueError(f"额度文件格式无效: {target}")
    return data.get("cooldowns", {})


def _write(target: Path, records: dict[str, Any]) -> None:
    target = _path(target)
    dirfd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        try:
            st = os.stat(target.name, dir_fd=dirfd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"拒绝软链接额度文件: {target}")
        except FileNotFoundError:
            pass
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"cooldowns": records}, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            # Ensure the destination wasn't swapped for a symlink before replacement.
            try:
                st = os.stat(target.name, dir_fd=dirfd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(f"拒绝软链接额度文件: {target}")
            except FileNotFoundError:
                pass
            os.replace(tmp_name, target.name, dst_dir_fd=dirfd)
            mode_fd = os.open(target.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dirfd)
            try:
                os.fchmod(mode_fd, 0o600)
            finally:
                os.close(mode_fd)
            os.fsync(dirfd)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
    finally:
        os.close(dirfd)


def _reset(record: Any, current: datetime) -> datetime | None:
    if not isinstance(record, dict) or not isinstance(record.get("reset_at"), str):
        return None
    try:
        reset = datetime.fromisoformat(record["reset_at"].replace("Z", "+00:00"))
    except ValueError:
        return None
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=current.tzinfo)
    return reset


def _canonical(member: str, team: dict[str, Any] | None) -> str:
    return resolve_member_id(member, team)


def set_cooldown(member: str, reset_at: str, reason: str = "", *, path: Path | None = None,
                 now: datetime | None = None, team: dict[str, Any] | None = None) -> dict[str, Any]:
    current = _now(now)
    canonical = _canonical(member, team)
    reset = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
    if not isinstance(reset, datetime):
        raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=current.tzinfo)
    if reset <= current:
        raise ValueError("重置时间已过；如需次日请显式传入日期")
    target = _path(path)
    with _locked(target):
        records = _load(target)
        records = {key: record for key, record in records.items()
                   if (r := _reset(record, current)) is not None and r > current}
        result = {"ok": True, "member": canonical, "reset_at": reset.isoformat(),
                  "reason": str(reason), "recorded_at": current.isoformat()}
        records[canonical] = {k: result[k] for k in ("reset_at", "reason", "recorded_at")}
        _write(target, records)
    return result


def clear_cooldown(member: str, *, path: Path | None = None, team: dict[str, Any] | None = None) -> dict[str, Any]:
    canonical = _canonical(member, team)
    target = _path(path)
    with _locked(target):
        records = _load(target)
        removed = records.pop(canonical, None) is not None
        if removed:
            current = _now(None)
            records = {key: record for key, record in records.items()
                       if (reset := _reset(record, current)) is not None and reset > current}
            _write(target, records)
    return {"ok": True, "member": canonical, "removed": removed}


def list_cooldowns(*, path: Path | None = None, now: datetime | None = None, prune: bool = True) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        records = _load(target)
        active: dict[str, Any] = {}
        discarded: list[str] = []
        for member, record in records.items():
            reset = _reset(record, current)
            if reset is None or reset <= current:
                discarded.append(member)
            else:
                active[member] = record
        if prune and discarded:
            _write(target, active)
    return {"ok": True, "path": str(target), "active": active,
            "expired_pruned": discarded if prune else []}


@contextmanager
def _read_lock(target: Path) -> Iterator[None]:
    # A hard-gate read never creates a directory or lock file. Writers create the
    # lock first; once present, readers share it and wait for complete transactions.
    target = _path(target)
    lock_path = Path(str(target) + ".lock")
    try:
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def check_available(member: str, *, path: Path | None = None, now: datetime | None = None,
                    team: dict[str, Any] | None = None) -> None:
    resolved_team = load_team() if team is None else team
    canonical = _canonical(member, resolved_team)
    member_cfg = resolved_team["members"][canonical]
    if member_cfg.get("paused") is True:
        reason = member_cfg.get("paused_reason", "")
        suffix = f"（原因：{reason}）" if reason else ""
        raise ValueError(f"成员 {canonical} 已暂停使用{suffix}")
    current = _now(now)
    record = list_cooldowns(path=path, now=current, prune=False)["active"].get(canonical)
    if record:
        raise ValueError(f"成员 {canonical} 额度冷却中，预计 {record['reset_at']} 重置（原因：{record.get('reason', '')}）")
