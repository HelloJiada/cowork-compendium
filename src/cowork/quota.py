"""Persistent member quota cooldowns used as dispatch hard gates."""
from __future__ import annotations

import copy
import fcntl
import errno
import json
import os
import re
import stat
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import STATE_DIR, load_team, resolve_member_id

_DEFAULT_COOLDOWN_FILE = STATE_DIR / "quota_cooldowns.json"
COOLDOWN_FILE = _DEFAULT_COOLDOWN_FILE
_TEST_SUITE_ACTIVE = False
_KEEP = object()

AGY_MODE_PRESETS: dict[str, dict[str, Any]] = {
    "cost_effective": {},
    "high_quality": {
        "default_model": "gemini-2.5-pro-high",
        "default_effort": "high",
        "model_by_task_kind": {
            "script": "gemini-2.5-flash-medium",
            "code": "gemini-2.5-pro-high",
            "research": "gemini-2.5-pro-high",
            "planning": "gemini-2.5-ultra-high",
            "writing": "gemini-2.5-pro-high",
            "novel_writing": "gemini-2.5-pro-high",
            "doc_review": "gemini-2.5-ultra-high",
            "second_opinion": "gemini-2.5-ultra-high",
        },
        "effort_by_task_kind": {
            "script": "medium",
            "code": "high",
            "research": "high",
            "planning": "high",
            "writing": "high",
            "novel_writing": "high",
            "doc_review": "high",
            "second_opinion": "high",
        },
        "task_profiles": {
            "local": {"model": None, "effort": None},
            "copy": {"model": "gemini-2.5-flash-medium", "effort": "medium"},
            "extract": {"model": "gemini-2.5-flash-medium", "effort": "medium"},
            "classify": {"model": "gemini-2.5-flash-medium", "effort": "medium"},
            "organize": {"model": "gemini-2.5-flash-medium", "effort": "medium"},
            "script": {"model": "gemini-2.5-flash-medium", "effort": "medium"},
            "screenshot": {"model": "gemini-2.5-flash-medium", "effort": "medium"},
            "document": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "simple_fix": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "research": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "development": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "reconstruction": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "design": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "requirements": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "code_review": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "doc_review": {"model": "gemini-2.5-pro-high", "effort": "high"},
            "visual_acceptance": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "technical_plan": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "cross_module": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "debug": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "architecture": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "core_review": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "decision": {"model": "gemini-2.5-ultra-high", "effort": "high"},
            "breakthrough": {"model": "gemini-2.5-ultra-high", "effort": "high"},
        },
    },
}

_DURATION_RE = re.compile(
    r"^\s*(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?\s*$",
    re.IGNORECASE,
)


def parse_duration(raw: str) -> timedelta:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"无效的持续时长: {raw!r}（示例: 2d21h, 3h30m, 45m）")
    match = _DURATION_RE.match(raw)
    if match is None or not any(match.groups()):
        raise ValueError(f"无效的持续时长: {raw!r}（示例: 2d21h, 3h30m, 45m）")
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if delta.total_seconds() <= 0:
        raise ValueError(f"持续时长必须大于 0: {raw!r}")
    return delta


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
    lock_path = Path(str(target) + ".lock")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度锁文件: {lock_path}") from exc
        raise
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


def _load_full_state(target: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    target = _path(target)
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return {}, {}, {}
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度文件: {target}") from exc
        raise
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cooldowns", {}), dict)
        or not isinstance(data.get("low_quota", {}), dict)
        or not isinstance(data.get("member_modes", {}), dict)
    ):
        raise ValueError(f"额度文件格式无效: {target}")
    return (
        data.get("cooldowns", {}),
        data.get("low_quota", {}),
        data.get("member_modes", {}),
    )


def _load_state(target: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    cooldowns, low_quota, _ = _load_full_state(target)
    return cooldowns, low_quota


def _write_full_state(
    target: Path,
    cooldowns: dict[str, Any],
    low_quota: dict[str, Any] | None = None,
    member_modes: dict[str, Any] | None = None,
) -> None:
    target = _path(target)
    payload: dict[str, Any] = {"cooldowns": cooldowns}
    if low_quota:
        payload["low_quota"] = low_quota
    if member_modes:
        payload["member_modes"] = member_modes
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
                json.dump(payload, stream, ensure_ascii=False, indent=2)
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


def _write_state(
    target: Path,
    cooldowns: dict[str, Any],
    low_quota: dict[str, Any] | None = None,
    member_modes: Any = _KEEP,
) -> None:
    if member_modes is _KEEP:
        try:
            _, _, existing_modes = _load_full_state(target)
        except (FileNotFoundError, ValueError):
            existing_modes = {}
        modes_to_write: dict[str, Any] | None = existing_modes or None
    else:
        modes_to_write = member_modes if isinstance(member_modes, dict) and member_modes else None
    _write_full_state(target, cooldowns, low_quota, modes_to_write)


def _write(target: Path, records: dict[str, Any]) -> None:
    try:
        _, existing_low, existing_modes = _load_full_state(target)
    except (FileNotFoundError, ValueError):
        existing_low, existing_modes = {}, {}
    _write_full_state(target, records, existing_low or None, existing_modes or None)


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


def _filter_low_quota(records: dict[str, Any], current: datetime) -> tuple[dict[str, Any], list[str]]:
    active: dict[str, Any] = {}
    discarded: list[str] = []
    for member, record in records.items():
        if not isinstance(record, dict):
            discarded.append(member)
            continue
        raw_reset = record.get("reset_at")
        if raw_reset is None:
            active[member] = record
            continue
        reset = _reset(record, current)
        if reset is None or reset <= current:
            discarded.append(member)
        else:
            active[member] = record
    return active, discarded


def _filter_member_modes(records: dict[str, Any], current: datetime) -> tuple[dict[str, Any], list[str]]:
    active: dict[str, Any] = {}
    discarded: list[str] = []
    for member, record in records.items():
        if not isinstance(record, dict):
            discarded.append(member)
            continue
        mode = record.get("mode")
        if not isinstance(mode, str) or mode not in AGY_MODE_PRESETS or mode == "cost_effective":
            discarded.append(member)
            continue
        reset = _reset(record, current)
        if reset is None or reset <= current:
            discarded.append(member)
        else:
            active[member] = record
    return active, discarded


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
        records, low_records, mode_records = _load_full_state(target)
        records = {key: record for key, record in records.items()
                   if (r := _reset(record, current)) is not None and r > current}
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        result = {"ok": True, "member": canonical, "reset_at": reset.isoformat(),
                  "reason": str(reason), "recorded_at": current.isoformat()}
        records[canonical] = {k: result[k] for k in ("reset_at", "reason", "recorded_at")}
        _write_full_state(target, records, low_records, mode_records)
    return result


def clear_cooldown(member: str, *, path: Path | None = None, now: datetime | None = None,
                   team: dict[str, Any] | None = None) -> dict[str, Any]:
    canonical = _canonical(member, team)
    target = _path(path)
    with _locked(target):
        records, low_records, mode_records = _load_full_state(target)
        removed = records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            records = {key: record for key, record in records.items()
                       if (reset := _reset(record, current)) is not None and reset > current}
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            _write_full_state(target, records, low_records, mode_records)
    return {"ok": True, "member": canonical, "removed": removed}


def set_low_quota(member: str, reason: str = "", *, reset_at: str | datetime | None = None,
                  path: Path | None = None, now: datetime | None = None,
                  team: dict[str, Any] | None = None) -> dict[str, Any]:
    current = _now(now)
    canonical = _canonical(member, team)
    reset_iso: str | None = None
    if reset_at is not None and (not isinstance(reset_at, str) or reset_at.strip()):
        reset = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
        if not isinstance(reset, datetime):
            raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
        if reset.tzinfo is None:
            reset = reset.replace(tzinfo=current.tzinfo)
        if reset <= current:
            raise ValueError("重置时间已过；如需次日请显式传入日期")
        reset_iso = reset.isoformat()
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records = _load_full_state(target)
        cooldowns = {key: record for key, record in cooldowns.items()
                     if (r := _reset(record, current)) is not None and r > current}
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        result = {"ok": True, "member": canonical, "reason": str(reason).strip(),
                  "reset_at": reset_iso, "recorded_at": current.isoformat()}
        low_records[canonical] = {k: result[k] for k in ("reason", "reset_at", "recorded_at")}
        _write_full_state(target, cooldowns, low_records, mode_records)
    return result


def clear_low_quota(member: str, *, path: Path | None = None, now: datetime | None = None,
                    team: dict[str, Any] | None = None) -> dict[str, Any]:
    canonical = _canonical(member, team)
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records = _load_full_state(target)
        removed = low_records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            cooldowns = {key: record for key, record in cooldowns.items()
                         if (reset := _reset(record, current)) is not None and reset > current}
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            _write_full_state(target, cooldowns, low_records, mode_records)
    return {"ok": True, "member": canonical, "removed": removed}


def list_low_quota(*, path: Path | None = None, now: datetime | None = None, prune: bool = True) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        cooldowns, low_records, mode_records = _load_full_state(target)
        active, discarded = _filter_low_quota(low_records, current)
        if prune and discarded:
            cooldowns = {key: record for key, record in cooldowns.items()
                         if (r := _reset(record, current)) is not None and r > current}
            active_modes, _ = _filter_member_modes(mode_records, current)
            _write_full_state(target, cooldowns, active, active_modes)
    return {"ok": True, "path": str(target), "active": active,
            "expired_pruned": discarded if prune else []}


def set_member_mode(
    member: str,
    mode: str,
    *,
    reset_at: str | datetime | None = None,
    duration: str | None = None,
    fallback_mode: str = "cost_effective",
    reason: str = "",
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current = _now(now)
    canonical = _canonical(member, team)
    if canonical != "agy_worker":
        raise ValueError(f"当前仅支持 agy_worker 动态模式切换，收到: {member!r} ({canonical!r})")
    if not isinstance(mode, str) or (norm_mode := mode.strip()) not in AGY_MODE_PRESETS:
        raise ValueError(f"不支持的成员模式: {mode!r}，允许值: {list(AGY_MODE_PRESETS)}")
    if not isinstance(fallback_mode, str) or (norm_fallback := fallback_mode.strip()) not in AGY_MODE_PRESETS:
        raise ValueError(f"不支持的回退模式: {fallback_mode!r}，允许值: {list(AGY_MODE_PRESETS)}")
    if norm_mode == "cost_effective":
        cleared = clear_member_mode(canonical, path=path, team=team)
        return {
            "ok": True,
            "member": canonical,
            "mode": "cost_effective",
            "fallback_mode": "cost_effective",
            "reset_at": None,
            "removed": cleared["removed"],
        }
    has_reset = reset_at is not None and (not isinstance(reset_at, str) or bool(reset_at.strip()))
    has_duration = duration is not None and (not isinstance(duration, str) or bool(duration.strip()))
    if has_reset and has_duration:
        raise ValueError("reset_at 与 duration 不能同时指定")
    if not has_reset and not has_duration:
        raise ValueError("定时模式切换必须指定 reset_at 或 duration 以确保到期自动恢复")
    if has_duration:
        if not isinstance(duration, str):
            raise ValueError("duration 必须是字符串（如 2d21h, 3h30m, 45m）")
        reset_dt = current + parse_duration(duration)
    else:
        reset_dt = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
        if not isinstance(reset_dt, datetime):
            raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=current.tzinfo)
        if reset_dt <= current:
            raise ValueError("重置时间已过；如需次日请显式传入日期")
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records = _load_full_state(target)
        cooldowns = {
            key: record for key, record in cooldowns.items()
            if (r := _reset(record, current)) is not None and r > current
        }
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        result = {
            "ok": True,
            "member": canonical,
            "mode": norm_mode,
            "fallback_mode": norm_fallback,
            "reset_at": reset_dt.isoformat(),
            "reason": str(reason).strip(),
            "recorded_at": current.isoformat(),
        }
        mode_records[canonical] = {
            k: result[k]
            for k in ("mode", "fallback_mode", "reset_at", "reason", "recorded_at")
        }
        _write_full_state(target, cooldowns, low_records, mode_records)
    return result


def clear_member_mode(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonical = _canonical(member, team)
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records = _load_full_state(target)
        removed = mode_records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            cooldowns = {
                key: record for key, record in cooldowns.items()
                if (reset := _reset(record, current)) is not None and reset > current
            }
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            _write_full_state(target, cooldowns, low_records, mode_records)
    return {"ok": True, "member": canonical, "removed": removed, "mode": "cost_effective"}


def list_member_modes(
    *,
    path: Path | None = None,
    now: datetime | None = None,
    prune: bool = True,
) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        cooldowns, low_records, mode_records = _load_full_state(target)
        active, discarded = _filter_member_modes(mode_records, current)
        if prune and discarded:
            cooldowns = {
                key: record for key, record in cooldowns.items()
                if (r := _reset(record, current)) is not None and r > current
            }
            active_low, _ = _filter_low_quota(low_records, current)
            _write_full_state(target, cooldowns, active_low, active)
    return {
        "ok": True,
        "path": str(target),
        "active": active,
        "expired_pruned": discarded if prune else [],
    }


def active_member_mode(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if _is_test_runner_unisolated(path):
        return None
    canonical = _canonical(member, team)
    modes = list_member_modes(path=path, now=now, prune=False)["active"]
    record = modes.get(canonical)
    return dict(record) if isinstance(record, dict) else None


def apply_member_modes(
    team: dict[str, Any],
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not isinstance(team, dict):
        return team
    members = team.get("members")
    if not isinstance(members, dict) or "agy_worker" not in members:
        return team
    existing_agy = members.get("agy_worker")
    if isinstance(existing_agy, dict) and existing_agy.get("_active_member_mode") == "high_quality":
        return team
    record = active_member_mode("agy_worker", path=path, now=now, team=team)
    if not isinstance(record, dict) or record.get("mode") != "high_quality":
        return team
    preset = AGY_MODE_PRESETS["high_quality"]
    copied = copy.deepcopy(team)
    agy_member = copied["members"]["agy_worker"]
    agy_member["_active_member_mode"] = "high_quality"
    cli_cfg = agy_member.get("cli")
    if not isinstance(cli_cfg, dict):
        return copied
    allowed = set(cli_cfg.get("allowed_models") or ())
    cli_cfg["default_model"] = preset["default_model"]
    cli_cfg["default_effort"] = preset["default_effort"]
    if "model_by_task_kind" in cli_cfg:
        cli_cfg["model_by_task_kind"] = {
            kind: model
            for kind, model in preset["model_by_task_kind"].items()
            if not allowed or model in allowed
        }
    if "effort_by_task_kind" in cli_cfg:
        cli_cfg["effort_by_task_kind"] = dict(preset["effort_by_task_kind"])
    profiles = cli_cfg.get("task_profiles")
    if isinstance(profiles, dict):
        labels = copied.get("task_profile_labels") if isinstance(copied.get("task_profile_labels"), dict) else {}
        for prof_key, prof_ov in preset["task_profiles"].items():
            model_val = prof_ov["model"]
            if model_val is not None and allowed and model_val not in allowed:
                continue
            if isinstance(profiles.get(prof_key), dict):
                profiles[prof_key]["model"] = model_val
                profiles[prof_key]["effort"] = prof_ov["effort"]
            else:
                profiles[prof_key] = {
                    "label": labels.get(prof_key, prof_key),
                    "model": model_val,
                    "effort": prof_ov["effort"],
                }
    return copied


def list_cooldowns(*, path: Path | None = None, now: datetime | None = None, prune: bool = True) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    unisolated_test = _is_test_runner_unisolated(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        records, low_records, mode_records = _load_full_state(target)
        active: dict[str, Any] = {}
        discarded: list[str] = []
        for member, record in records.items():
            reset = _reset(record, current)
            if reset is None or reset <= current:
                discarded.append(member)
            else:
                active[member] = record
        active_low, discarded_low = _filter_low_quota(low_records, current)
        active_modes, discarded_modes = _filter_member_modes(mode_records, current)
        if prune and (discarded or discarded_low or (discarded_modes and not unisolated_test)):
            modes_to_persist = mode_records if unisolated_test else active_modes
            _write_full_state(target, active, active_low, modes_to_persist)
    return {"ok": True, "path": str(target), "active": active,
            "low_quota": active_low,
            "member_modes": {} if unisolated_test else active_modes,
            "expired_pruned": discarded if prune else [],
            "low_quota_expired_pruned": discarded_low if prune else []}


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
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度锁文件: {lock_path}") from exc
        raise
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


def _active_quota_maps(*, path: Path | None = None, now: datetime | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    snapshot = list_cooldowns(path=path, now=now, prune=False)
    active_cd = snapshot.get("active")
    active_low = snapshot.get("low_quota")
    return (
        active_cd if isinstance(active_cd, dict) else {},
        active_low if isinstance(active_low, dict) else {},
    )


def effective_low_quota(team: dict[str, Any] | None = None, *, path: Path | None = None,
                        now: datetime | None = None,
                        dynamic_low: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    resolved_team = load_team() if team is None else team
    if dynamic_low is None:
        _, dynamic_low = _active_quota_maps(path=path, now=now)
    merged: dict[str, dict[str, Any]] = {}
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict):
            continue
        static_low = cfg.get("quota_status") == "low"
        dyn = dynamic_low.get(ident) if isinstance(dynamic_low, dict) else None
        if isinstance(dyn, dict):
            reason = str(dyn.get("reason") or cfg.get("quota_note") or "").strip()
            merged[ident] = {
                "reason": reason,
                "reset_at": dyn.get("reset_at"),
                "recorded_at": dyn.get("recorded_at"),
                "source": "dynamic",
            }
        elif static_low:
            merged[ident] = {
                "reason": str(cfg.get("quota_note") or "").strip(),
                "reset_at": None,
                "recorded_at": None,
                "source": "config",
            }
    return merged


def _zone_for_name(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name in ("Asia/Shanghai", "PRC", "UTC+8", "GMT+8"):
            return timezone(timedelta(hours=8))
        return timezone.utc


def active_avoid_window(member_cfg: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any] | None:
    """Return active avoid-window metadata if `now` falls inside member's configured peak/avoid window."""
    aw = member_cfg.get("avoid_windows")
    if not isinstance(aw, dict):
        return None
    tz_name = str(aw.get("timezone") or "Asia/Shanghai").strip()
    weekdays = aw.get("weekdays")
    ranges = aw.get("ranges")
    if not isinstance(weekdays, list) or not isinstance(ranges, list):
        return None
    local_now = _now(now).astimezone(_zone_for_name(tz_name))
    if local_now.isoweekday() not in weekdays:
        return None
    minutes_now = local_now.hour * 60 + local_now.minute
    for raw in ranges:
        if not isinstance(raw, str) or "-" not in raw:
            continue
        start_s, end_s = raw.split("-", 1)
        try:
            s_h, s_m = (int(x) for x in start_s.split(":", 1))
            e_h, e_m = (int(x) for x in end_s.split(":", 1))
        except ValueError:
            continue
        if (s_h * 60 + s_m) <= minutes_now < (e_h * 60 + e_m):
            return {
                "active": True,
                "window": raw,
                "ends_at": end_s,
                "timezone": tz_name,
                "note": str(aw.get("note") or f"高峰时段 {raw}（{tz_name}）尽量不用").strip(),
            }
    return None


def member_availability(team: dict[str, Any] | None = None, *, path: Path | None = None,
                        now: datetime | None = None,
                        cooldowns: dict[str, Any] | None = None,
                        dynamic_low: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Unified read-only availability snapshot for every configured member."""
    resolved_team = load_team() if team is None else team
    current = _now(now)
    if cooldowns is None or dynamic_low is None:
        snap_cd, snap_low = _active_quota_maps(path=path, now=current)
        if cooldowns is None:
            cooldowns = snap_cd
        if dynamic_low is None:
            dynamic_low = snap_low
    low_map = effective_low_quota(resolved_team, dynamic_low=dynamic_low)
    result: dict[str, dict[str, Any]] = {}
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict):
            continue
        avoid_now = active_avoid_window(cfg, now=current)
        aw_cfg = cfg.get("avoid_windows") if isinstance(cfg.get("avoid_windows"), dict) else None
        base_entry = {
            "id": ident,
            "name": cfg.get("name") or ident,
            "family": cfg.get("family"),
            "avoid_recommended": bool(avoid_now),
            "avoid_window": avoid_now,
            "avoid_windows_schedule": aw_cfg,
        }
        if cfg.get("paused") is True:
            result[ident] = {
                **base_entry,
                "state": "paused",
                "available": False,
                "available_at": None,
                "reason": cfg.get("paused_reason") or None,
                "source": "config",
            }
        elif isinstance(cooldowns.get(ident), dict):
            cd = cooldowns[ident]
            result[ident] = {
                **base_entry,
                "state": "cooldown",
                "available": False,
                "available_at": cd.get("reset_at"),
                "reason": cd.get("reason") or None,
                "source": "dynamic",
            }
        elif ident in low_map:
            low = low_map[ident]
            reason = low.get("reason") or None
            if avoid_now:
                note = avoid_now["note"]
                reason = f"【高峰时段尽量不用 {avoid_now['window']}】{reason}" if reason and note not in reason else (reason or note)
            result[ident] = {
                **base_entry,
                "state": "low_quota",
                "available": True,
                "available_at": low.get("reset_at"),
                "reason": reason,
                "source": low.get("source"),
            }
        elif avoid_now:
            result[ident] = {
                **base_entry,
                "state": "low_quota",
                "available": True,
                "available_at": avoid_now.get("ends_at"),
                "reason": avoid_now["note"],
                "source": "avoid_window",
            }
        else:
            result[ident] = {
                **base_entry,
                "state": "available",
                "available": True,
                "available_at": None,
                "reason": None,
                "source": None,
            }
    return result


def live_routing(
    team: dict[str, Any] | None = None,
    *,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Compute real-time channel routing buckets per task_kind from live member availability."""
    resolved_team = load_team() if team is None else team
    avail = (
        member_availability(resolved_team, path=path, now=now)
        if availability is None
        else availability
    )
    routing = resolved_team.get("channel_routing")
    if not isinstance(routing, dict):
        return {}
    result: dict[str, dict[str, list[str]]] = {}
    for kind, channels in routing.items():
        if not isinstance(channels, list):
            continue
        full_quota: list[str] = []
        low_quota: list[str] = []
        unavailable: list[str] = []
        for channel in channels:
            if not isinstance(channel, str) or not channel.strip():
                continue
            try:
                canonical = resolve_member_id(channel, resolved_team)
            except ValueError:
                full_quota.append(channel)
                continue
            state = (avail.get(canonical) or {}).get("state", "available")
            if state == "available":
                full_quota.append(channel)
            elif state == "low_quota":
                low_quota.append(channel)
            else:
                unavailable.append(channel)
        result[kind] = {
            "available": full_quota,
            "low_quota": low_quota,
            "unavailable": unavailable,
        }
    return result


def live_review_candidates(
    team: dict[str, Any] | None = None,
    *,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return currently dispatchable review_candidates (excluding paused/cooldown) in priority order."""
    resolved_team = load_team() if team is None else team
    avail = (
        member_availability(resolved_team, path=path, now=now)
        if availability is None
        else availability
    )
    candidates = resolved_team.get("review_candidates")
    if not isinstance(candidates, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            canonical = resolve_member_id(raw, resolved_team)
        except ValueError:
            continue
        if canonical in seen:
            continue
        seen.add(canonical)
        entry = avail.get(canonical)
        if not isinstance(entry, dict) or not entry.get("available"):
            continue
        result.append(
            {
                "id": canonical,
                "name": entry.get("name") or canonical,
                "family": entry.get("family"),
                "state": entry.get("state"),
                "avoid_recommended": bool(entry.get("avoid_recommended")),
            }
        )
    result.sort(key=lambda item: (1 if item.get("avoid_recommended") else 0))
    return result


def fallback_candidates(
    failed_member: str,
    *,
    task_kind: str | None = None,
    exclude_families: Sequence[str] = (),
    exclude_members: Sequence[str] = (),
    team: dict[str, Any] | None = None,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return next-in-line dispatchable fallback channels for a failed/cooling member."""
    resolved_team = load_team() if team is None else team
    avail = (
        member_availability(resolved_team, path=path, now=now)
        if availability is None
        else availability
    )
    excluded_ids: set[str] = set()
    for raw in (failed_member, *exclude_members):
        if isinstance(raw, str) and raw.strip():
            try:
                excluded_ids.add(resolve_member_id(raw, resolved_team))
            except ValueError:
                pass
    excluded_fams = {
        fam.strip() for fam in exclude_families if isinstance(fam, str) and fam.strip()
    }
    routing = resolved_team.get("channel_routing")
    channels: list[str] = []
    if isinstance(task_kind, str) and isinstance(routing, dict) and isinstance(routing.get(task_kind), list):
        channels = [c for c in routing[task_kind] if isinstance(c, str) and c.strip()]
    else:
        review_list = resolved_team.get("review_candidates")
        if isinstance(review_list, list):
            channels = [c for c in review_list if isinstance(c, str) and c.strip()]

    full_quota: list[dict[str, Any]] = []
    low_quota: list[dict[str, Any]] = []
    seen_members: set[str] = set()
    for channel in channels:
        try:
            canonical = resolve_member_id(channel, resolved_team)
        except ValueError:
            continue
        if canonical in excluded_ids or canonical in seen_members:
            continue
        seen_members.add(canonical)
        entry = avail.get(canonical)
        if not isinstance(entry, dict) or not entry.get("available"):
            continue
        family = entry.get("family")
        if isinstance(family, str) and family in excluded_fams:
            continue
        item = {
            "channel": channel,
            "member": canonical,
            "name": entry.get("name") or canonical,
            "family": family,
            "state": entry.get("state"),
            "avoid_recommended": bool(entry.get("avoid_recommended")),
        }
        if entry.get("state") == "available" and not entry.get("avoid_recommended"):
            full_quota.append(item)
        else:
            low_quota.append(item)
    low_quota.sort(key=lambda item: (1 if item.get("avoid_recommended") else 0))
    return [*full_quota, *low_quota]


def format_fallback_hint(
    failed_member: str,
    *,
    task_kind: str | None = None,
    exclude_families: Sequence[str] = (),
    exclude_members: Sequence[str] = (),
    team: dict[str, Any] | None = None,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> str:
    """Format a concise one-line machine fallback suggestion when a member is rate-limited or cooling."""
    try:
        candidates = fallback_candidates(
            failed_member,
            task_kind=task_kind,
            exclude_families=exclude_families,
            exclude_members=exclude_members,
            team=team,
            availability=availability,
            path=path,
            now=now,
        )
    except Exception:
        return ""
    if not candidates:
        return ""
    full = [
        f"{item['channel']}({item['name']}/{item['family']})"
        for item in candidates
        if item.get("state") == "available"
    ]
    low = [
        f"{item['channel']}({item['name']}/{item['family']})"
        for item in candidates
        if item.get("state") == "low_quota"
    ]
    scope = task_kind.strip() if isinstance(task_kind, str) and task_kind.strip() else "同任务"
    if full and low:
        return (
            f"\n[fallback-candidates] {scope} 满血跨家族补位: {', '.join(full)}"
            f" | 低额度备选: {', '.join(low)}"
        )
    if full:
        return f"\n[fallback-candidates] {scope} 满血跨家族补位: {', '.join(full)}"
    return f"\n[fallback-candidates] {scope} 暂无满血候选 | 低额度备选: {', '.join(low)}"


DEFAULT_AUTO_COOLDOWN_MINUTES = 60
_MIN_AUTO_COOLDOWN_MINUTES = 5
_MAX_AUTO_COOLDOWN_DAYS = 7

_QUOTA_EXHAUSTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:http\s*status\s*:?\s*|status[\"']?\s*[:=]\s*|\berror_code[\"']?\s*[:=]\s*|\b)429\b[^.\n]{0,80}(?:too\s+many|rate|limit|quota|credit|额度|限流)", re.IGNORECASE),
    re.compile(r"\b(?:http\s*429|429\s+too\s+many\s+requests)\b", re.IGNORECASE),
    re.compile(r"you(?:'|’)ve\s+hit\s+your\s+usage\s+limit", re.IGNORECASE),
    re.compile(r"\b(?:usage\s+limit(?:\s+reached|\s+exceeded)?|rate[_\s-]?limit[_\s-]?exceeded|quota[_\s-]?exceeded|insufficient[_\s-]?quota|resource[_\s-]?exhausted|too\s+many\s+requests)\b", re.IGNORECASE),
    re.compile(r"\b(?:insufficient\s+balance|balance\s+is\s+insufficient|out\s+of\s+credits|credits?\s+exhausted|credit\s+limit\s+exceeded)\b", re.IGNORECASE),
    re.compile(r"(?:429\s*额度已用尽|额度已用尽|额度不足|余额不足|超出配额|配额已用尽|触发限流|请求频率超限|调用额度已耗尽)"),
)
_ISO_RESET_RE = re.compile(
    r"\b(20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)
_REL_EN_RE = re.compile(
    r"(?:try\s+again|retry|reset(?:s)?|available)\s+(?:in|after)\s+"
    r"(?:(\d+)\s*(?:days?|d)\s*)?"
    r"(?:(\d+)\s*(?:hours?|hrs?|h)\s*)?"
    r"(?:(\d+)\s*(?:minutes?|mins?|m)\s*)?"
    r"(?:(\d+)\s*(?:seconds?|secs?|s))?",
    re.IGNORECASE,
)
_REL_ZH_RE = re.compile(
    r"(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分钟)?\s*(?:后|之后)(?:重试|恢复|重置)"
)
_CLOCK_RESET_RE = re.compile(
    r"(?:reset(?:s)?\s+at|try\s+again\s+at|恢复时间|重置时间|预计\s*)[^\d]{0,12}(\d{1,2}:\d{2})(?:\s*(am|pm))?",
    re.IGNORECASE,
)


def _is_test_runner_unisolated(path: Path | None) -> bool:
    if (
        path is not None
        or os.environ.get("COWORK_QUOTA_FILE")
        or COOLDOWN_FILE != _DEFAULT_COOLDOWN_FILE
    ):
        return False
    if _TEST_SUITE_ACTIVE or "pytest" in sys.modules:
        return True
    main_mod = sys.modules.get("__main__")
    if getattr(main_mod, "__package__", None) == "unittest":
        return True
    main_file = getattr(main_mod, "__file__", None)
    if isinstance(main_file, str) and Path(main_file).name.startswith("test_"):
        return True
    return False


def detect_quota_exhaustion(text: str | None) -> str | None:
    """Return a concise matched snippet when text indicates provider 429 / quota exhaustion."""
    if not isinstance(text, str) or not text.strip():
        return None
    if "处于额度冷却期" in text or "已自动登记" in text:
        return None
    for pattern in _QUOTA_EXHAUSTION_PATTERNS:
        match = pattern.search(text)
        if match:
            snippet = " ".join(match.group(0).split())
            return snippet[:120]
    return None


def extract_reset_at(
    text: str | None,
    *,
    now: datetime | None = None,
    member: str | None = None,
    default_minutes: int = DEFAULT_AUTO_COOLDOWN_MINUTES,
) -> datetime:
    """Infer a future reset timestamp from error text, official quota cache, or safe default."""
    current = _now(now)
    min_dt = current + timedelta(minutes=_MIN_AUTO_COOLDOWN_MINUTES)
    max_dt = current + timedelta(days=_MAX_AUTO_COOLDOWN_DAYS)
    raw = text or ""

    # 1. Explicit ISO-8601 future timestamp in provider error
    for match in _ISO_RESET_RE.finditer(raw):
        try:
            parsed = datetime.fromisoformat(match.group(1).replace(" ", "T").replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=current.tzinfo)
            if parsed > current:
                return max(min_dt, min(parsed, max_dt))
        except ValueError:
            continue

    # 2. Explicit relative duration ("try again in 2 hours 15 minutes", "30 分钟后重试")
    rel = _REL_EN_RE.search(raw)
    if rel and any(rel.groups()):
        days, hrs, mins, secs = (int(g or 0) for g in rel.groups())
        delta = timedelta(days=days, hours=hrs, minutes=mins, seconds=secs)
        if delta.total_seconds() > 0:
            return max(min_dt, min(current + delta, max_dt))

    rel_zh = _REL_ZH_RE.search(raw)
    if rel_zh and any(rel_zh.groups()):
        hrs, mins = (int(g or 0) for g in rel_zh.groups())
        delta = timedelta(hours=hrs, minutes=mins)
        if delta.total_seconds() > 0:
            return max(min_dt, min(current + delta, max_dt))

    # 3. Explicit clock time near reset wording ("resets at 17:05", "5:05 PM")
    clock = _CLOCK_RESET_RE.search(raw)
    if clock:
        hhmm, ampm = clock.group(1), (clock.group(2) or "").lower()
        try:
            hh, mm = (int(part) for part in hhmm.split(":"))
            if ampm == "pm" and 1 <= hh < 12:
                hh += 12
            elif ampm == "am" and hh == 12:
                hh = 0
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                candidate = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if candidate <= current:
                    candidate += timedelta(days=1)
                return max(min_dt, min(candidate, max_dt))
        except ValueError:
            pass

    # 4. Official provider quota cache reset_at if available and in the future
    if member:
        try:
            from . import provider_quota
            cached = provider_quota.get_cached_quotas().get(member)
            raw_official = cached.get("reset_at") if isinstance(cached, dict) else None
            if isinstance(raw_official, str) and raw_official.strip():
                parsed = datetime.fromisoformat(raw_official.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=current.tzinfo)
                if parsed > current:
                    return max(min_dt, min(parsed, max_dt))
        except Exception:
            pass

    # 5. Safe fallback window (default 60 minutes)
    minutes = max(_MIN_AUTO_COOLDOWN_MINUTES, int(default_minutes))
    return current + timedelta(minutes=minutes)


def auto_record_cooldown(
    member: str,
    error_text: str | None,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
    default_minutes: int = DEFAULT_AUTO_COOLDOWN_MINUTES,
) -> dict[str, Any] | None:
    """Detect provider 429/usage-limit exhaustion and persist a cross-session cooldown."""
    matched = detect_quota_exhaustion(error_text)
    if matched is None:
        return None
    if _is_test_runner_unisolated(path):
        return None
    current = _now(now)
    canonical = _canonical(member, team)
    reset_dt = extract_reset_at(
        error_text, now=current, member=canonical, default_minutes=default_minutes,
    )
    reason = f"自动检测限流/额度耗尽: {matched}"
    return set_cooldown(
        canonical,
        reset_dt,
        reason,
        path=path,
        now=current,
        team=team,
    )
