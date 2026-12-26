"""Local dashboard for the existing HTTP MCP server. No web imports in CLI paths."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path

from . import budget, cli, config, monitor, pm, provider_quota, quota, router

_AGY_TRANSCRIPT_LOCK = threading.Lock()
# path_str -> (st_ino, st_mtime_ns, st_size, byte_offset, list[(timestamp_epoch, day_str, uncached_in, cached_in, out_tok)])
_AGY_TRANSCRIPT_CACHE: dict[
    str, tuple[int, int, int, int, list[tuple[float, str, int, int, int]]]
] = {}
_AGY_SIG_CACHE: tuple[float, tuple[int, int, int]] = (0.0, (0, 0, 0))


def _is_test_runner() -> bool:
    if quota._TEST_SUITE_ACTIVE or "pytest" in sys.modules:
        return True
    main_mod = sys.modules.get("__main__")
    if getattr(main_mod, "__package__", None) == "unittest":
        return True
    main_file = getattr(main_mod, "__file__", None)
    return isinstance(main_file, str) and Path(main_file).name.startswith("test_")


def _antigravity_brain_dir() -> Path | None:
    override = os.environ.get("COWORK_ANTIGRAVITY_BRAIN_DIR")
    if override is not None:
        cleaned = override.strip()
        return Path(cleaned) if cleaned else None
    if _is_test_runner():
        return None
    candidate = Path.home() / ".gemini" / "antigravity" / "brain"
    try:
        return candidate if candidate.is_dir() else None
    except OSError:
        return None


def _parse_antigravity_transcript_bytes(raw_bytes: bytes) -> list[tuple[float, str, int, int, int]]:
    rows: list[tuple[float, str, int, int, int]] = []
    if not raw_bytes:
        return rows
    text = raw_bytes.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        if '"input_tokens"' not in line and '"output_tokens"' not in line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue
        if not isinstance(item, dict):
            continue
        in_tok = item.get("input_tokens")
        out_tok = item.get("output_tokens")
        cache_tok = item.get("cache_read_tokens")
        if not isinstance(in_tok, (int, float)) and not isinstance(out_tok, (int, float)):
            continue
        ts_dt = _parse_timeline_timestamp(item.get("created_at"))
        if ts_dt is None:
            continue
        uncached = _timeline_token_int(in_tok)
        cached = _timeline_token_int(cache_tok)
        output = _timeline_token_int(out_tok)
        if uncached == 0 and cached == 0 and output == 0:
            continue
        rows.append((ts_dt.timestamp(), ts_dt.strftime("%Y-%m-%d"), uncached, cached, output))
    return rows


def _parse_antigravity_transcript_usage(
    path: Path,
    *,
    st: os.stat_result | None = None,
) -> list[tuple[float, str, int, int, int]]:
    try:
        stat_res = st if st is not None else path.stat()
    except OSError:
        return []
    key = str(path)
    with _AGY_TRANSCRIPT_LOCK:
        cached_entry = _AGY_TRANSCRIPT_CACHE.get(key)
    if (
        cached_entry is not None
        and len(cached_entry) == 5
        and cached_entry[0] == stat_res.st_ino
        and cached_entry[1] == stat_res.st_mtime_ns
        and cached_entry[2] == stat_res.st_size
    ):
        return list(cached_entry[4])

    base_offset = 0
    base_rows: list[tuple[float, str, int, int, int]] = []
    if (
        cached_entry is not None
        and len(cached_entry) == 5
        and cached_entry[0] == stat_res.st_ino
        and stat_res.st_size >= cached_entry[2]
        and stat_res.st_size > cached_entry[3]
    ):
        base_offset = cached_entry[3]
        base_rows = list(cached_entry[4])

    try:
        with path.open("rb") as handle:
            if base_offset > 0:
                handle.seek(base_offset)
            chunk = handle.read()
    except OSError:
        return list(base_rows)

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        new_offset = base_offset
        merged_rows = base_rows
    else:
        complete = chunk[: last_nl + 1]
        new_offset = base_offset + last_nl + 1
        added_rows = _parse_antigravity_transcript_bytes(complete)
        merged_rows = [*base_rows, *added_rows] if base_rows else added_rows

    with _AGY_TRANSCRIPT_LOCK:
        _AGY_TRANSCRIPT_CACHE[key] = (
            stat_res.st_ino,
            stat_res.st_mtime_ns,
            stat_res.st_size,
            new_offset,
            list(merged_rows),
        )
    return list(merged_rows)


def _antigravity_recent_usage_rows(*, now: datetime | None = None) -> list[tuple[float, str, int, int, int]]:
    """Read-only numeric usage rows from local Antigravity transcripts modified within 26h."""
    brain_dir = _antigravity_brain_dir()
    if brain_dir is None or not brain_dir.is_dir():
        return []
    local_now = (now if isinstance(now, datetime) else datetime.now()).astimezone()
    cutoff_ts = (local_now - timedelta(hours=26)).timestamp()
    rows: list[tuple[float, str, int, int, int]] = []
    seen_keys: set[str] = set()
    try:
        entries = list(brain_dir.iterdir())
    except OSError:
        return []
    for conv in entries:
        transcript = conv / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            st = transcript.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff_ts:
            continue
        key = str(transcript)
        seen_keys.add(key)
        file_rows = _parse_antigravity_transcript_usage(transcript, st=st)
        if file_rows:
            rows.extend(file_rows)
    if seen_keys:
        with _AGY_TRANSCRIPT_LOCK:
            for stale_key in list(_AGY_TRANSCRIPT_CACHE):
                if stale_key not in seen_keys and len(_AGY_TRANSCRIPT_CACHE) > 256:
                    _AGY_TRANSCRIPT_CACHE.pop(stale_key, None)
    return rows


def _antigravity_transcript_signature() -> tuple[int, int, int]:
    global _AGY_SIG_CACHE
    mono = time.monotonic()
    if mono - _AGY_SIG_CACHE[0] < 5.0:
        return _AGY_SIG_CACHE[1]
    brain_dir = _antigravity_brain_dir()
    if brain_dir is None or not brain_dir.is_dir():
        _AGY_SIG_CACHE = (mono, (0, 0, 0))
        return (0, 0, 0)
    cutoff_ts = time.time() - 26 * 3600
    count = 0
    max_mtime = 0
    total_size = 0
    try:
        for conv in brain_dir.iterdir():
            transcript = conv / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = transcript.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff_ts:
                continue
            count += 1
            if st.st_mtime_ns > max_mtime:
                max_mtime = st.st_mtime_ns
            total_size += st.st_size
    except OSError:
        pass
    sig = (count, max_mtime, total_size)
    _AGY_SIG_CACHE = (mono, sig)
    return sig


def _live_tail(lines: int) -> list[str]:
    if lines <= 0:
        return []
    path = monitor._check_path(monitor._monitor_dir() / "live.log")
    # live.log is append-only. Read backwards so a refresh doesn't scan its history.
    try:
        with path.open("rb") as stream:
            position = stream.seek(0, 2)
            chunks = []
            count = 0
            while position and count <= lines:
                size = min(8192, position)
                position -= size
                stream.seek(position)
                chunk = stream.read(size)
                chunks.append(chunk)
                count += chunk.count(b"\n")
    except FileNotFoundError:
        return []
    return b"".join(reversed(chunks)).decode("utf-8", "replace").splitlines()[-lines:]


def _member_today(stats: Mapping, acceptance: Mapping) -> dict:
    calls = int(stats.get("calls") or 0)
    input_tokens = int(stats.get("input_tokens") or 0)
    cached = int(stats.get("cached_input_tokens") or 0)
    uncached = int(stats.get("uncached_input_tokens") or 0)
    output = int(stats.get("output_tokens") or 0)
    passed = int(acceptance.get("passed") or 0)
    failed = int(acceptance.get("failed") or 0)
    total = passed + failed
    return {
        "calls": calls,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "output_tokens": output,
        "cache_hit_ratio": round(cached / input_tokens, 4) if input_tokens > 0 else None,
        "pass_rate": round(passed / total, 4) if total > 0 else None,
    }


def _member_quota(key: str, entry: Mapping, cooldown: object, limits: Mapping,
                  today: Mapping, low_quota: Mapping | None = None,
                  official_quota: Mapping | None = None) -> dict:
    empty_cd = {
        "cooldown_reset_at": None,
        "cooldown_recorded_at": None,
        "cooldown_reason": None,
    }
    if bool(entry.get("paused")):
        return {
            "state": "paused",
            "remaining_ratio": 0.0,
            "cap_dimension": None,
            "used": None,
            "cap": None,
            **empty_cd,
        }
    if isinstance(cooldown, dict):
        return {
            "state": "cooldown",
            "remaining_ratio": 0.0,
            "cap_dimension": "cooldown",
            "used": None,
            "cap": None,
            "cooldown_reset_at": cooldown.get("reset_at"),
            "cooldown_recorded_at": cooldown.get("recorded_at"),
            "cooldown_reason": cooldown.get("reason"),
        }
    if isinstance(official_quota, Mapping):
        raw_ratio = official_quota.get("remaining_ratio")
        if not isinstance(raw_ratio, bool) and isinstance(raw_ratio, (int, float)):
            ratio = max(0.0, min(1.0, float(raw_ratio)))
            if ratio <= 0.0:
                state = "exhausted"
            elif ratio <= 0.20:
                state = "low"
            elif ratio <= 0.45:
                state = "warn"
            else:
                state = "available"
            return {
                "state": state,
                "remaining_ratio": round(ratio, 4),
                "cap_dimension": "official_window",
                "used": None,
                "cap": None,
                "source": official_quota.get("source") or "official_cli",
                "window_label": official_quota.get("window_label"),
                "reset_at": official_quota.get("reset_at"),
                "balance_amount": official_quota.get("balance_amount"),
                "balance_currency": official_quota.get("balance_currency"),
                "balance_cap": official_quota.get("balance_cap"),
                **empty_cd,
            }
    is_low_marked = bool(low_quota) or entry.get("quota_status") == "low"
    candidates: list[tuple[float, str, int, int]] = []
    for budget_key, dimension, used_key in (
        ("member_daily_calls", "calls", "calls"),
        ("member_daily_input_tokens", "input_tokens", "input_tokens"),
        ("member_daily_output_tokens", "output_tokens", "output_tokens"),
    ):
        table = limits.get(budget_key)
        if not isinstance(table, Mapping):
            continue
        cap = table.get(key)
        if type(cap) is not int or cap <= 0:
            continue
        used = int(today.get(used_key) or 0)
        ratio = max(0.0, min(1.0, (cap - used) / cap))
        candidates.append((ratio, dimension, used, cap))
    if not candidates:
        if is_low_marked:
            return {
                "state": "low",
                "remaining_ratio": 0.2,
                "cap_dimension": None,
                "used": None,
                "cap": None,
                **empty_cd,
            }
        return {
            "state": "available",
            "remaining_ratio": 1.0,
            "cap_dimension": None,
            "used": None,
            "cap": None,
            **empty_cd,
        }
    ratio, dimension, used, cap = min(candidates, key=lambda item: item[0])
    if ratio <= 0.0:
        state = "exhausted"
    elif ratio <= 0.20:
        state = "low"
    elif ratio <= 0.45:
        state = "warn"
    else:
        state = "available"
    if is_low_marked and state in ("available", "warn"):
        state = "low"
        ratio = min(ratio, 0.2)
    return {
        "state": state,
        "remaining_ratio": ratio,
        "cap_dimension": dimension,
        "used": used,
        "cap": cap,
        **empty_cd,
    }


def build_overview_payload(*, day: str | None = None, runs_limit: int = 30, live_lines: int = 40) -> dict:
    status = cli.status()
    team = config.load_team()
    quota_snap = quota.list_cooldowns(prune=False)
    cooldowns = quota_snap.get("active") if isinstance(quota_snap.get("active"), Mapping) else {}
    dynamic_low = quota_snap.get("low_quota") if isinstance(quota_snap.get("low_quota"), Mapping) else {}
    member_modes = quota_snap.get("member_modes") if isinstance(quota_snap.get("member_modes"), Mapping) else {}
    low_map = quota.effective_low_quota(team, dynamic_low=dict(dynamic_low))
    availability = quota.member_availability(
        team, cooldowns=dict(cooldowns), dynamic_low=dict(dynamic_low),
    )
    snapshot = budget.ledger_snapshot()
    summary = budget.summarize(day, snapshot=snapshot)
    by_member = summary.get("by_member") if isinstance(summary.get("by_member"), Mapping) else {}
    acceptance_by_member = (
        summary.get("acceptance", {}).get("by_member")
        if isinstance(summary.get("acceptance"), Mapping) else {}
    )
    if not isinstance(acceptance_by_member, Mapping):
        acceptance_by_member = {}
    limits = team.get("budget") if isinstance(team.get("budget"), Mapping) else {}
    official_quotas = provider_quota.get_cached_quotas()
    target_day = day or budget.today()
    agy_rows = _antigravity_recent_usage_rows()
    agy_today_stats: dict[str, int] = {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
    }
    for _ts, row_day, uncached, cached, output in agy_rows:
        if row_day == target_day:
            agy_today_stats["calls"] += 1
            agy_today_stats["uncached_input_tokens"] += uncached
            agy_today_stats["cached_input_tokens"] += cached
            agy_today_stats["input_tokens"] += uncached + cached
            agy_today_stats["output_tokens"] += output
    members = []
    for key, entry in team["members"].items():
        if entry.get("hidden") is True:
            continue
        base_stats = dict(by_member.get(key) or {})
        if key == "antigravity" and agy_today_stats["calls"] > 0:
            for field, val in agy_today_stats.items():
                base_stats[field] = int(base_stats.get(field) or 0) + val
        member_today = _member_today(
            base_stats,
            acceptance_by_member.get(key) or {},
        )
        cooldown = cooldowns.get(key)
        low_info = low_map.get(key)
        mode_raw = member_modes.get(key)
        active_mode = (
            {
                "mode": mode_raw.get("mode"),
                "reset_at": mode_raw.get("reset_at"),
                "fallback_mode": mode_raw.get("fallback_mode", "cost_effective"),
            }
            if isinstance(mode_raw, Mapping)
            else None
        )
        official_info = official_quotas.get(key) or (
            official_quotas.get("antigravity") if key == "agy_worker" else None
        )
        members.append({
            "id": key, "name": entry.get("name") or key, "family": entry.get("family"),
            "paused": bool(entry.get("paused")), "paused_reason": entry.get("paused_reason"),
            "cooldown": cooldown,
            "low_quota": low_info,
            "active_mode": active_mode,
            "availability": availability.get(key),
            "is_pm": key == status["pm"],
            "today": member_today,
            "quota": _member_quota(
                key, entry, cooldown, limits, member_today,
                low_quota=low_info, official_quota=official_info,
            ),
        })
    runs = monitor.list_runs(limit=runs_limit)
    for run in runs:
        run["tokens"] = budget._normalize_usage(run.get("usage"))
    token_timeline = _build_token_timeline(snapshot, extra_antigravity_rows=agy_rows)
    return {
        "ok": True, "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "active_pm": status["pm"], "members": members, "runs": runs,
        "board": pm.board(snapshot),
        "report": router.cost_efficiency_report(day=day, snapshot=snapshot), "budget": summary,
        "token_timeline": token_timeline,
        "live_tail": _live_tail(live_lines),
    }


_TIMELINE_TIMESTAMP_FIELDS = ("finished_at", "started_at", "recorded_at", "ts")


def _parse_timeline_timestamp(value: object) -> datetime | None:
    """Parse a ledger timestamp and normalize it into the local timezone."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value)).astimezone()
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        for fmt in (
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y-%m-%d %H:%M:%S",
        ):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    try:
        return parsed.astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _attempt_timestamp(attempt: Mapping) -> datetime | None:
    for field in _TIMELINE_TIMESTAMP_FIELDS:
        parsed = _parse_timeline_timestamp(attempt.get(field))
        if parsed is not None:
            return parsed
    return None


def _timeline_canonical_member(raw: object, team: Mapping | None) -> str:
    member = str(raw).strip() if raw is not None else ""
    if not member:
        member = "unknown"
    if isinstance(team, Mapping):
        try:
            return config.resolve_member_id(member, dict(team))
        except ValueError:
            pass
    for suffix in ("_ro", "_rw"):
        if member.endswith(suffix) and len(member) > len(suffix):
            return member[: -len(suffix)]
    return member


def _empty_timeline_bucket(hour: datetime) -> dict:
    return {
        "hour": hour.strftime("%Y-%m-%dT%H:%M"),
        "label": hour.strftime("%H:%M"),
        "tokens": 0,
        "cached": 0,
        "uncached": 0,
        "output": 0,
        "calls": 0,
    }


def _timeline_token_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value < 0 or value != value:
        return 0
    return int(value)


def _build_token_timeline(
    snapshot: Mapping,
    *,
    now: datetime | None = None,
    extra_antigravity_rows: list[tuple[float, str, int, int, int]] | None = None,
) -> dict:
    """Build a read-only 24-hour hourly token timeline from a ledger snapshot."""
    local_now = (now if isinstance(now, datetime) else datetime.now()).astimezone()
    current_hour = local_now.replace(minute=0, second=0, microsecond=0)
    window_start = current_hour - timedelta(hours=23)
    hours = [window_start + timedelta(hours=offset) for offset in range(24)]
    index_by_hour = {hour: index for index, hour in enumerate(hours)}
    buckets = [_empty_timeline_bucket(hour) for hour in hours]
    member_buckets: dict[str, list[dict]] = {}
    try:
        team = config.load_team()
    except (OSError, ValueError, TypeError):
        team = None
    attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
    if not isinstance(attempts, list):
        attempts = []
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            continue
        timestamp = _attempt_timestamp(attempt)
        if timestamp is None:
            continue
        hour = timestamp.replace(minute=0, second=0, microsecond=0)
        bucket_index = index_by_hour.get(hour)
        if bucket_index is None:
            continue
        member = _timeline_canonical_member(
            attempt.get("member") or attempt.get("worker"), team
        )
        input_tokens = _timeline_token_int(attempt.get("input_tokens"))
        output_tokens = _timeline_token_int(attempt.get("output_tokens"))
        cached = _timeline_token_int(attempt.get("cached_input_tokens"))
        uncached = _timeline_token_int(attempt.get("uncached_input_tokens"))
        tokens = input_tokens + output_tokens
        rows = member_buckets.get(member)
        if rows is None:
            rows = [_empty_timeline_bucket(hour_value) for hour_value in hours]
            member_buckets[member] = rows
        for target in (buckets[bucket_index], rows[bucket_index]):
            target["tokens"] += tokens
            target["cached"] += cached
            target["uncached"] += uncached
            target["output"] += output_tokens
            target["calls"] += 1
    agy_timeline_rows = (
        extra_antigravity_rows
        if extra_antigravity_rows is not None
        else _antigravity_recent_usage_rows(now=local_now)
    )
    if agy_timeline_rows:
        agy_rows_hourly = member_buckets.get("antigravity")
        if agy_rows_hourly is None:
            agy_rows_hourly = [_empty_timeline_bucket(hour_value) for hour_value in hours]
            member_buckets["antigravity"] = agy_rows_hourly
        for ts_epoch, _row_day, uncached, cached, output_tokens in agy_timeline_rows:
            dt = datetime.fromtimestamp(ts_epoch).astimezone(local_now.tzinfo)
            hour = dt.replace(minute=0, second=0, microsecond=0)
            bucket_index = index_by_hour.get(hour)
            if bucket_index is None:
                continue
            tokens = uncached + cached + output_tokens
            for target in (buckets[bucket_index], agy_rows_hourly[bucket_index]):
                target["tokens"] += tokens
                target["cached"] += cached
                target["uncached"] += uncached
                target["output"] += output_tokens
                target["calls"] += 1
    by_member = {
        member: {
            "total_tokens": sum(bucket["tokens"] for bucket in member_hourly),
            "total_calls": sum(bucket["calls"] for bucket in member_hourly),
            "buckets": member_hourly,
        }
        for member, member_hourly in sorted(member_buckets.items())
    }
    return {
        "bucket_minutes": 60,
        "window_hours": 24,
        "total_tokens": sum(bucket["tokens"] for bucket in buckets),
        "total_calls": sum(bucket["calls"] for bucket in buckets),
        "buckets": buckets,
        "by_member": by_member,
    }


def _task_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[\w-][\w.-]{0,159}", value):
        raise ValueError("任务编号无效")
    return value


_HISTORY_RANGE_MODES = frozenset({"today", "day", "7d", "30d", "all"})
_HISTORY_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_history_day(value: object) -> str:
    if not isinstance(value, str) or not _HISTORY_DAY_RE.fullmatch(value):
        raise ValueError("日期格式无效，应为 YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise ValueError("日期格式无效，应为 YYYY-MM-DD") from None
    return value


def _history_row_day(row: Mapping) -> str | None:
    raw_day = row.get("day")
    if isinstance(raw_day, str) and _HISTORY_DAY_RE.fullmatch(raw_day):
        try:
            datetime.strptime(raw_day, "%Y-%m-%d")
            return raw_day
        except ValueError:
            pass
    ts = _attempt_timestamp(row)
    if ts is not None:
        return ts.strftime("%Y-%m-%d")
    return None


def _date_range_inclusive(start_str: str, end_str: str) -> list[str]:
    start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
    end_date = datetime.strptime(end_str, "%Y-%m-%d").date()
    days = (end_date - start_date).days
    return [(start_date + timedelta(days=offset)).isoformat() for offset in range(days + 1)]


def build_history_payload(
    *,
    range_mode: str | None = None,
    day: str | None = None,
    today: str | None = None,
) -> dict:
    raw_range = range_mode.strip() if isinstance(range_mode, str) else range_mode
    raw_day = day.strip() if isinstance(day, str) else day
    has_range = raw_range is not None and raw_range != ""
    has_day = raw_day is not None and raw_day != ""
    if not has_range:
        mode = "day" if has_day else "today"
    else:
        mode = str(raw_range)
    if mode not in _HISTORY_RANGE_MODES:
        raise ValueError("不支持的时间范围")
    day_str = _validate_history_day(str(raw_day)) if has_day else None
    if mode == "day" and day_str is None:
        raise ValueError("按日查询必须提供 day 参数")
    if mode != "day" and day_str is not None:
        raise ValueError("仅 range=day 允许指定 day 参数")
    if today is not None and today != "":
        today_str = _validate_history_day(today)
    else:
        today_str = _validate_history_day(budget.today())

    snapshot = budget.ledger_snapshot()
    raw_attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
    raw_acceptances = snapshot.get("acceptances") if isinstance(snapshot, Mapping) else None
    attempts_list = raw_attempts if isinstance(raw_attempts, list) else []
    acceptances_list = raw_acceptances if isinstance(raw_acceptances, list) else []

    attempts_by_day: dict[str, list[dict]] = {}
    acceptances_by_day: dict[str, list[dict]] = {}
    all_days_set: set[str] = set()

    for row in attempts_list:
        if not isinstance(row, Mapping):
            continue
        row_day = _history_row_day(row)
        if row_day is None:
            continue
        all_days_set.add(row_day)
        attempts_by_day.setdefault(row_day, []).append(dict(row))

    for row in acceptances_list:
        if not isinstance(row, Mapping):
            continue
        row_day = _history_row_day(row)
        if row_day is None:
            continue
        all_days_set.add(row_day)
        acceptances_by_day.setdefault(row_day, []).append(dict(row))

    available_days = sorted(all_days_set, reverse=True)
    available_day_stats = []
    for d in available_days:
        calls = 0
        total_tokens = 0
        for row in attempts_by_day.get(d, ()):
            if row.get("cached"):
                continue
            calls += 1
            total_tokens += _timeline_token_int(row.get("input_tokens")) + _timeline_token_int(
                row.get("output_tokens")
            )
        available_day_stats.append({
            "day": d,
            "calls": calls,
            "total_tokens": total_tokens,
        })

    today_date = datetime.strptime(today_str, "%Y-%m-%d").date()
    if mode == "today":
        selected_days = [today_str]
    elif mode == "day":
        assert day_str is not None
        selected_days = [day_str]
    elif mode == "7d":
        selected_days = [(today_date - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    elif mode == "30d":
        selected_days = [(today_date - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    else:
        selected_days = sorted(available_days) if available_days else [today_str]
    selected_day_set = set(selected_days)

    if mode in ("7d", "30d"):
        daily_days = list(selected_days)
    elif mode == "all":
        if available_days:
            min_day = available_days[-1]
            max_day = available_days[0]
            span = (
                datetime.strptime(max_day, "%Y-%m-%d").date()
                - datetime.strptime(min_day, "%Y-%m-%d").date()
            ).days
            if span <= 31:
                daily_days = _date_range_inclusive(min_day, max_day)
            else:
                daily_days = sorted(available_days)
        else:
            daily_days = [today_str]
    else:
        target_day = today_str if mode == "today" else day_str
        assert target_day is not None
        recent_7 = {(today_date - timedelta(days=i)).isoformat() for i in range(6, -1, -1)}
        merged = sorted(recent_7 | all_days_set | {target_day})
        if len(merged) > 14:
            idx = merged.index(target_day)
            start = max(0, idx - 6)
            end = start + 14
            if end > len(merged):
                end = len(merged)
                start = max(0, end - 14)
            daily_days = merged[start:end]
        else:
            daily_days = merged

    daily = []
    for d in daily_days:
        day_attempts = attempts_by_day.get(d, [])
        day_acceptances = acceptances_by_day.get(d, [])
        day_summary = budget._summarize_attempts(day_attempts, d)
        day_totals = day_summary["totals"]
        day_acc = budget._summarize_acceptances(day_acceptances, None)
        day_report = router.cost_efficiency_report(
            day=None,
            snapshot={"attempts": day_attempts, "acceptances": day_acceptances},
        )
        in_tok = int(day_totals.get("input_tokens") or 0)
        cached_tok = int(day_totals.get("cached_input_tokens") or 0)
        uncached_tok = int(day_totals.get("uncached_input_tokens") or 0)
        out_tok = int(day_totals.get("output_tokens") or 0)
        daily.append({
            "day": d,
            "calls": int(day_totals.get("calls") or 0),
            "estimated_calls": int(day_totals.get("estimated_calls") or 0),
            "input_tokens": in_tok,
            "uncached_input_tokens": uncached_tok,
            "cached_input_tokens": cached_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "cache_hit_ratio": round(cached_tok / in_tok, 4) if in_tok > 0 else 0,
            "total_tasks": day_report["total_tasks"],
            "passed_tasks": day_report["passed_tasks"],
            "first_pass_tasks": day_report["first_pass_tasks"],
            "first_pass_rate": day_report["first_pass_rate"],
            "avg_rework_rounds": day_report["avg_rework_rounds"],
            "acceptance_passed": day_acc["passed"],
            "acceptance_failed": day_acc["failed"],
            "pass_rate": day_acc["pass_rate"],
            "selected": True if mode == "all" else (d in selected_day_set),
        })

    scoped_attempts: list[dict] = []
    scoped_acceptances: list[dict] = []
    for d in selected_days:
        scoped_attempts.extend(attempts_by_day.get(d, ()))
        scoped_acceptances.extend(acceptances_by_day.get(d, ()))

    scope_day_key = (
        today_str
        if mode == "today"
        else (day_str if mode == "day" else f"{selected_days[0]}..{selected_days[-1]}")
    )
    summary = budget._summarize_attempts(scoped_attempts, scope_day_key)
    summary["acceptance"] = budget._summarize_acceptances(scoped_acceptances, None)
    report = router.cost_efficiency_report(
        day=None,
        snapshot={"attempts": scoped_attempts, "acceptances": scoped_acceptances},
    )

    label_map = {
        "today": f"今日 ({today_str})",
        "day": f"单日 {day_str}",
        "7d": "近 7 天",
        "30d": "近 30 天",
        "all": "全部累计",
    }
    scope = {
        "mode": mode,
        "day": today_str if mode == "today" else (day_str if mode == "day" else None),
        "label": label_map[mode],
        "start_day": selected_days[0],
        "end_day": selected_days[-1],
        "day_count": len(selected_days),
        "is_today": (mode == "today") or (mode == "day" and day_str == today_str),
        "today": today_str,
    }
    return {
        "ok": True,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": scope,
        "available_days": available_days,
        "available_day_stats": available_day_stats,
        "daily": daily,
        "summary": summary,
        "report": report,
    }


def build_task_detail_payload(task_id: str) -> dict:
    _task_id(task_id)
    snapshot = budget.ledger_snapshot(task_id=task_id)
    attempts = snapshot["attempts"]
    acceptances = snapshot["acceptances"]
    path = pm.ROOT / "tasks" / task_id / "brief.md"
    brief = thread = None
    if not any(p.is_symlink() for p in (path.parent.parent, path.parent, path)) and path.is_file():
        brief = path.read_text(encoding="utf-8")
        if brief:
            thread = pm.export_thread(task_id, snapshot)["content"]
    try:
        resume = cli.resume_task(task_id, dry_run=True)
    except (ValueError, OSError):
        resume = None
    return {
        "ok": True, "task_id": task_id, "brief": brief, "attempts": attempts,
        "acceptances": acceptances, "thread": thread, "resume": resume,
    }


_LOCAL = r"(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?"


def validate_local_write_request(headers: Mapping[str, str]) -> None:
    fields = {}
    for key, value in headers.items():
        name = key.lower()
        if name in ("host", "origin", "sec-fetch-site"):
            if name in fields:
                raise PermissionError("请求来源不唯一")
            fields[name] = value
    for name, pattern in (("host", _LOCAL), ("origin", r"https?://" + _LOCAL)):
        if name == "origin" and name not in fields:
            continue
        match = re.fullmatch(pattern, fields.get(name, ""), re.ASCII | re.IGNORECASE)
        if not match or (match[1] and not 1 <= int(match[1]) <= 65535):
            raise PermissionError("仅接受本机请求")
    if fields.get("sec-fetch-site", "none") not in ("same-origin", "none"):
        raise PermissionError("拒绝跨站请求")


def _signature() -> tuple:
    folder = monitor._monitor_dir()
    result = []
    for path in (folder / "runs.json", folder / "live.log", budget.ledger_path(), quota._path(None), config.TEAM_FILE):
        try:
            stat = path.stat()
            result.append((stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            result.append(None)
    result.append(budget.today())
    try:
        snap = quota.list_cooldowns(prune=False)
        active = snap.get("active")
        active_low = snap.get("low_quota")
        active_modes = snap.get("member_modes")
    except (OSError, ValueError, TypeError):
        active = {}
        active_low = {}
        active_modes = {}
    cooldown_snapshot = tuple(sorted(
        (key, value.get("reset_at") if isinstance(value, dict) else None)
        for key, value in (active.items() if isinstance(active, dict) else ())
    ))
    low_entries = tuple(sorted(
        (
            key,
            value.get("reason") if isinstance(value, dict) else None,
            value.get("reset_at") if isinstance(value, dict) else None,
        )
        for key, value in (active_low.items() if isinstance(active_low, dict) else ())
    ))
    mode_entries = tuple(sorted(
        (
            key,
            value.get("mode") if isinstance(value, dict) else None,
            value.get("reset_at") if isinstance(value, dict) else None,
        )
        for key, value in (active_modes.items() if isinstance(active_modes, dict) else ())
    ))
    low_snapshot = (*low_entries, *mode_entries) if mode_entries else low_entries
    result.append(cooldown_snapshot)
    result.append(low_snapshot)
    result.append(monitor.running_liveness_signature())
    result.append(provider_quota.cache_signature())
    result.append(_antigravity_transcript_signature())
    result.append(datetime.now().astimezone().strftime("%Y-%m-%dT%H"))
    return tuple(result)


async def _events(request):
    previous = None
    last_sent = time.monotonic()
    while not await request.is_disconnected():
        signature = await asyncio.to_thread(_signature)
        if previous != signature:
            previous = signature
            payload = await asyncio.to_thread(build_overview_payload)
            last_sent = time.monotonic()
            yield f"event: overview\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        elif time.monotonic() - last_sent >= 15:
            last_sent = time.monotonic()
            yield ": ping\n\n"
        await asyncio.sleep(1.0)


def register_routes(mcp_server) -> None:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

    provider_quota.ensure_poller_started()
    no_store = {"Cache-Control": "no-store"}

    @mcp_server.custom_route("/", methods=["GET"])
    async def home(request: Request):
        return RedirectResponse(url="/dashboard", status_code=302)

    @mcp_server.custom_route("/dashboard", methods=["GET"])
    async def dashboard(request: Request):
        path = Path(__file__).with_suffix(".html")
        return HTMLResponse(await asyncio.to_thread(path.read_text, encoding="utf-8"), headers={
            **no_store, "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                                       "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
                                       "frame-ancestors 'none'; base-uri 'none'",
        })

    @mcp_server.custom_route("/compendium", methods=["GET"])
    async def compendium(request: Request):
        path = config.ROOT / "reports" / "compendium-visualization.html"
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return HTMLResponse("团队图谱尚未生成", status_code=404)
        return HTMLResponse(await asyncio.to_thread(path.read_text, encoding="utf-8"), headers=no_store)

    @mcp_server.custom_route("/api/overview", methods=["GET"])
    async def overview(request: Request):
        return JSONResponse(await asyncio.to_thread(build_overview_payload), headers=no_store)

    @mcp_server.custom_route("/api/history", methods=["GET"])
    async def history(request: Request):
        range_mode = request.query_params.get("range") or None
        day = request.query_params.get("day") or None
        try:
            data = await asyncio.to_thread(
                build_history_payload, range_mode=range_mode, day=day
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400, headers=no_store)
        return JSONResponse(data, headers=no_store)

    @mcp_server.custom_route("/api/tasks/{task_id:path}", methods=["GET"])
    async def detail(request: Request):
        try:
            data = await asyncio.to_thread(build_task_detail_payload, request.path_params["task_id"])
        except ValueError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400)
        return JSONResponse(data, headers=no_store)

    @mcp_server.custom_route("/api/stream", methods=["GET"])
    async def stream(request: Request):
        return StreamingResponse(_events(request), media_type="text/event-stream",
                                 headers={**no_store, "X-Accel-Buffering": "no"})

    @mcp_server.custom_route("/api/resume", methods=["POST"])
    @mcp_server.custom_route("/api/cleanup", methods=["POST"])
    async def write(request: Request):
        try:
            validate_local_write_request(request.headers)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象")
            cleanup = request.url.path.endswith("/cleanup")
            dry_run = body.get("dry_run", cleanup)
            if not isinstance(dry_run, bool):
                raise ValueError("dry_run 必须是布尔值")
            if cleanup:
                data = await asyncio.to_thread(cli.cleanup_state, stale_hours=body.get("stale_hours", 2.0),
                                               dry_run=dry_run)
            else:
                member = body.get("member")
                if member is not None and (not isinstance(member, str) or not member.strip()):
                    raise ValueError("成员名无效")
                data = await asyncio.to_thread(cli.resume_task, _task_id(body.get("task_id")),
                                               member=member, dry_run=dry_run)
        except (ValueError, OSError, RuntimeError) as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400)
        return JSONResponse(data, headers=no_store)
