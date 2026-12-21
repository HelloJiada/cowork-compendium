"""Dispatch usage ledger with optional budget enforcement.

Dispatches record start and finish events under the same attempt id. Summaries
merge the pair for call and token accounting. When budget enforcement is
enabled, a start event also reserves the call against the daily budget.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import STATE_DIR, resolve_member_id

logger = logging.getLogger("cowork.budget")

USAGE_DIR = STATE_DIR / "usage"
LEDGER_FILE = USAGE_DIR / "ledger.jsonl"
CHARS_PER_TOKEN = 4

_BUDGET_KEYS = frozenset({
    "enforce",
    "daily_calls",
    "daily_input_tokens",
    "daily_output_tokens",
    "member_daily_calls",
    "member_daily_input_tokens",
    "member_daily_output_tokens",
})
_MEMBER_CAP_KEYS = frozenset({
    "member_daily_calls",
    "member_daily_input_tokens",
    "member_daily_output_tokens",
})


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(_now() if ts is None else ts))


def today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def estimate_tokens(chars: int) -> int:
    if not isinstance(chars, int) or chars <= 0:
        return 0
    return (chars + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def ledger_path() -> Path:
    override = os.environ.get("COWORK_USAGE_FILE")
    if override:
        return Path(override).expanduser().absolute()
    return Path(LEDGER_FILE)


def _check_path(path: Path) -> Path:
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor not in (Path("/var"), Path("/tmp")):
            raise ValueError(f"拒绝软链接用量路径: {cursor}")
    return path


@contextmanager
def _ledger_lock() -> Iterator[Path]:
    target = _check_path(ledger_path())
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(target.with_suffix(target.suffix + ".lock"))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield target
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
    except OSError as exc:
        logger.warning("usage ledger read failed path=%s err=%s", path, exc)
    return events


def _append_event(path: Path, event: dict[str, Any]) -> None:
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _normalize_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}

    def pick(keys: tuple[str, ...]) -> int | None:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                return int(value)
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            for key in ("cached_tokens", "cache_read_tokens"):
                value = details.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                    return int(value)
        return None

    result: dict[str, int] = {}
    input_tokens = pick(("input_tokens", "inputTokens", "prompt_tokens", "input"))
    cached = pick(("cached_input_tokens", "cache_read_input_tokens", "cacheRead", "cached_tokens"))
    output_tokens = pick(("output_tokens", "outputTokens", "completion_tokens", "output"))
    if input_tokens is not None:
        result["input_tokens"] = input_tokens
    if cached is not None:
        result["cached_input_tokens"] = cached
    if output_tokens is not None:
        result["output_tokens"] = output_tokens
    return result


def _merge_attempts(events: list[dict[str, Any]], day: str | None = None) -> list[dict[str, Any]]:
    attempts: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        if event.get("kind") == "acceptance" or event.get("phase") == "acceptance":
            continue
        attempt_id = event.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            attempt_id = f"_anon_{index}"
        current = attempts.get(attempt_id)
        if current is None:
            current = {
                "attempt_id": attempt_id,
                "day": event.get("day"),
                "member": event.get("member") or "unknown",
                "worker": event.get("worker"),
                "model": event.get("model"),
                "task_kind": event.get("task_kind"),
                "task_profile": event.get("task_profile"),
                "task_id": event.get("task_id"),
                "session_id": event.get("session_id"),
                "source": event.get("source"),
                "requested_effort": event.get("requested_effort"),
                "effective_effort": event.get("effective_effort"),
                "effort_clamped": event.get("effort_clamped"),
                "route_reason": event.get("route_reason"),
                "prompt_chars": int(event.get("prompt_chars") or 0),
                "output_chars": int(event.get("output_chars") or 0),
                "input_tokens": int(event.get("input_tokens") or 0),
                "cached_input_tokens": int(event.get("cached_input_tokens") or 0),
                "output_tokens": int(event.get("output_tokens") or 0),
                "estimated": bool(event.get("estimated", False)),
                "cached": bool(event.get("cached", False)),
                "outcome": event.get("outcome") or "running",
                "duration_ms": event.get("duration_ms"),
                "error": event.get("error"),
            }
            attempts[attempt_id] = current
            order.append(attempt_id)
            continue
        if event.get("phase") == "finish":
            for key in (
                "output_chars", "output_tokens", "duration_ms",
                "outcome", "error", "cached", "effort_clamped",
            ):
                if event.get(key) is not None:
                    current[key] = event[key]
            if event.get("input_tokens") is not None:
                current["input_tokens"] = int(event["input_tokens"])
                if "estimated" in event:
                    current["estimated"] = bool(event["estimated"])
            if event.get("cached_input_tokens") is not None:
                current["cached_input_tokens"] = int(event["cached_input_tokens"])
        else:
            # Older/flat event without phases: last event wins for outcome fields.
            for key in ("outcome", "output_chars", "output_tokens", "duration_ms", "error"):
                if event.get(key) is not None:
                    current[key] = event[key]
    rows = [attempts[attempt_id] for attempt_id in order]
    if day is not None:
        rows = [row for row in rows if row.get("day") == day]
    return rows


def _zero_totals() -> dict[str, int]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "estimated_calls": 0,
    }


def _summarize_attempts(rows: list[dict[str, Any]], day: str) -> dict[str, Any]:
    totals = _zero_totals()
    totals["cache_hits"] = 0
    by_member: dict[str, dict[str, int]] = {}
    by_task_kind: dict[str, int] = {}
    by_model: dict[str, int] = {}
    by_outcome: dict[str, int] = {}

    def bucket(table: dict[str, dict[str, int]], key: str) -> dict[str, int]:
        if key not in table:
            table[key] = {
                "calls": 0, "cache_hits": 0,
                "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
            }
        return table[key]

    for row in rows:
        member_row = bucket(by_member, str(row.get("member") or "unknown"))
        if row.get("cached"):
            totals["cache_hits"] += 1
            member_row["cache_hits"] += 1
            outcome = str(row.get("outcome") or "cache_hit")
            by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
            continue
        totals["calls"] += 1
        totals["input_tokens"] += int(row.get("input_tokens") or 0)
        totals["cached_input_tokens"] += int(row.get("cached_input_tokens") or 0)
        totals["output_tokens"] += int(row.get("output_tokens") or 0)
        if row.get("estimated"):
            totals["estimated_calls"] += 1
        member_row["calls"] += 1
        member_row["input_tokens"] += int(row.get("input_tokens") or 0)
        member_row["output_tokens"] += int(row.get("output_tokens") or 0)
        member_row["cached_input_tokens"] += int(row.get("cached_input_tokens") or 0)
        kind = str(row.get("task_kind") or "unknown")
        by_task_kind[kind] = by_task_kind.get(kind, 0) + 1
        model = str(row.get("model") or "unknown")
        by_model[model] = by_model.get(model, 0) + 1
        outcome = str(row.get("outcome") or "running")
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
    return {
        "day": day,
        "totals": totals,
        "by_member": by_member,
        "by_task_kind": by_task_kind,
        "by_model": by_model,
        "by_outcome": by_outcome,
    }


def _summarize_acceptances(events: list[dict[str, Any]], day: str | None) -> dict[str, Any]:
    passed = failed = 0
    by_member: dict[str, dict[str, int]] = {}
    by_task_kind: dict[str, dict[str, int]] = {}
    rows = [
        event for event in events
        if isinstance(event, dict)
        and (event.get("kind") == "acceptance" or event.get("phase") == "acceptance")
        and (day is None or event.get("day") == day)
    ]
    for event in rows:
        outcome = event.get("outcome")
        if outcome == "passed":
            passed += 1
        elif outcome == "failed":
            failed += 1
        else:
            continue
        for table, key in ((by_member, str(event.get("member") or "unknown")),
                           (by_task_kind, str(event.get("task_kind") or "unknown"))):
            row = table.setdefault(key, {"passed": 0, "failed": 0})
            row["passed" if outcome == "passed" else "failed"] += 1
    total = passed + failed
    return {
        "passed": passed,
        "failed": failed,
        "pass_rate": round(passed / total, 4) if total else None,
        "by_member": by_member,
        "by_task_kind": by_task_kind,
    }


def summarize(day: str | None = None) -> dict[str, Any]:
    target_day = day or today()
    with _ledger_lock() as path:
        events = _read_events(path)
    summary = _summarize_attempts(_merge_attempts(events, target_day), target_day)
    summary["acceptance"] = _summarize_acceptances(events, target_day)
    return summary


def _canonical_member(member: str, team: dict[str, Any] | None) -> str:
    if isinstance(member, str) and team is not None:
        try:
            return resolve_member_id(member, team)
        except ValueError:
            return member
    return member if isinstance(member, str) else "unknown"


def _load_team_for(team: dict[str, Any] | None) -> dict[str, Any]:
    if team is not None:
        return team
    from .config import load_team
    return load_team()


def _enforce_limits(
    member: str,
    event: dict[str, Any],
    events: list[dict[str, Any]],
    team: dict[str, Any],
) -> None:
    limits = team.get("budget")
    if not isinstance(limits, dict) or limits.get("enforce") is False:
        return
    day = event["day"]
    rows = _merge_attempts(events, day)
    pending = dict(event)
    pending["attempt_id"] = "__pending__"
    pending["outcome"] = "running"
    summary = _summarize_attempts([*rows, pending], day)
    totals = summary["totals"]
    member_totals = summary["by_member"].get(member, {
        "calls": 0, "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
    })

    def fail(dimension: str, used: int, cap: int, scope: str = "") -> None:
        prefix = f"{scope} " if scope else ""
        raise ValueError(
            f"预算超限：{prefix}{dimension} 已用/预计 {used}，上限 {cap}（{day}，成员 {member}）；"
            "拒绝派单，调整 config/team.json 的 budget 或等待次日重置"
        )

    for scope, table, calls_cap, input_cap, output_cap in (
        (
            "全局",
            totals,
            limits.get("daily_calls"),
            limits.get("daily_input_tokens"),
            limits.get("daily_output_tokens"),
        ),
        (
            f"成员 {member}",
            member_totals,
            (limits.get("member_daily_calls") or {}).get(member),
            (limits.get("member_daily_input_tokens") or {}).get(member),
            (limits.get("member_daily_output_tokens") or {}).get(member),
        ),
    ):
        if isinstance(calls_cap, int) and table["calls"] > calls_cap:
            fail("调用次数", table["calls"], calls_cap, scope)
        if isinstance(input_cap, int) and table["input_tokens"] > input_cap:
            fail("输入 token", table["input_tokens"], input_cap, scope)
        if isinstance(output_cap, int) and table["output_tokens"] >= output_cap:
            fail("输出 token", table["output_tokens"], output_cap, scope)


def begin_dispatch(
    *,
    member: str,
    prompt_chars: int = 0,
    team: dict[str, Any] | None = None,
    model: str | None = None,
    requested_effort: str | None = None,
    effective_effort: str | None = None,
    effort_clamped: str | None = None,
    route_reason: str | None = None,
    task_kind: str | None = None,
    task_profile: str | None = None,
    source: str = "dispatch",
    worker: str | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
) -> str:
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    prompt_chars = int(prompt_chars or 0)
    event = {
        "ts": _iso(),
        "day": today(),
        "attempt_id": uuid.uuid4().hex,
        "phase": "start",
        "member": canonical,
        "worker": worker or member,
        "model": model,
        "requested_effort": requested_effort,
        "effective_effort": effective_effort,
        "effort_clamped": effort_clamped,
        "route_reason": route_reason,
        "task_kind": task_kind,
        "task_profile": task_profile,
        "task_id": task_id,
        "session_id": session_id,
        "source": source,
        "prompt_chars": prompt_chars,
        "input_tokens": estimate_tokens(prompt_chars),
        "output_chars": 0,
        "output_tokens": 0,
        "estimated": True,
        "outcome": "running",
        "cached": False,
    }
    with _ledger_lock() as path:
        events = _read_events(path)
        _enforce_limits(canonical, event, events, data)
        _append_event(path, event)
    return event["attempt_id"]


def finish_dispatch(
    attempt_id: str,
    *,
    outcome: str = "ok",
    output_chars: int = 0,
    usage: dict[str, Any] | None = None,
    duration_ms: float | None = None,
    error: str | None = None,
    cached: bool = False,
) -> None:
    normalized = _normalize_usage(usage)
    output_chars = int(output_chars or 0)
    event: dict[str, Any] = {
        "ts": _iso(),
        "day": today(),
        "attempt_id": attempt_id,
        "phase": "finish",
        "outcome": outcome,
        "output_chars": output_chars,
        "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
        "cached": bool(cached),
    }
    if error:
        event["error"] = error
    if "input_tokens" in normalized:
        event["input_tokens"] = normalized["input_tokens"]
    if "cached_input_tokens" in normalized:
        event["cached_input_tokens"] = normalized["cached_input_tokens"]
    if "output_tokens" in normalized:
        event["output_tokens"] = normalized["output_tokens"]
        event["estimated"] = False
    else:
        event["output_tokens"] = estimate_tokens(output_chars)
        event["estimated"] = True
    with _ledger_lock() as path:
        # Parent cleanup and child completion can race. Keep the first terminal result.
        if _is_open(_read_events(path), attempt_id):
            _append_event(path, event)


def record_cache_hit(
    *,
    member: str,
    team: dict[str, Any] | None = None,
    model: str | None = None,
    effective_effort: str | None = None,
    task_kind: str | None = None,
    task_profile: str | None = None,
    task_id: str | None = None,
    prompt_chars: int = 0,
    source: str = "dispatch_cli",
) -> str:
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    event = {
        "ts": _iso(),
        "day": today(),
        "attempt_id": uuid.uuid4().hex,
        "phase": "finish",
        "kind": "dispatch",
        "member": canonical,
        "worker": member,
        "model": model,
        "task_id": task_id,
        "task_kind": task_kind,
        "task_profile": task_profile,
        "source": source,
        "prompt_chars": int(prompt_chars or 0),
        "input_tokens": 0,
        "output_chars": 0,
        "output_tokens": 0,
        "estimated": False,
        "outcome": "cache_hit",
        "cached": True,
    }
    with _ledger_lock() as path:
        _append_event(path, event)
    return event["attempt_id"]


def record_acceptance(
    *,
    member: str,
    task_kind: str,
    outcome: str,
    team: dict[str, Any] | None = None,
    reviewer: str | None = None,
    reason: str | None = None,
    source: str = "check_delivery",
    model: str | None = None,
    effective_effort: str | None = None,
    task_profile: str | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
    require_match: bool = False,
) -> None:
    if outcome not in ("passed", "failed"):
        raise ValueError("acceptance outcome must be passed or failed")
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    with _ledger_lock() as path:
        events = _read_events(path)
        rows = _merge_attempts(events)
        used = {
            event.get("source_attempt_id")
            for event in events
            if isinstance(event, dict) and isinstance(event.get("source_attempt_id"), str)
        }
        candidates = [
            row for row in reversed(rows)
            if row.get("member") == canonical
            and row.get("task_kind") == task_kind
            and not row.get("cached")
            and row.get("attempt_id") not in used
            and (attempt_id is None or row.get("attempt_id") == attempt_id)
            and (task_id is None or row.get("task_id") == task_id)
            and row.get("outcome") not in (None, "running")
            and (outcome != "passed" or row.get("outcome") == "ok")
        ]
        # Legacy unscoped calls must never guess between different eligible attempts.
        ambiguous = attempt_id is None and task_id is None and len(candidates) > 1
        match = candidates[0] if candidates and not ambiguous else None
        if require_match and match is None:
            raise ValueError("派单不存在、已验收或与任务不符")
        event = {
            "ts": _iso(),
            "day": today(),
            "attempt_id": uuid.uuid4().hex,
            "phase": "acceptance",
            "kind": "acceptance",
            "member": canonical,
            "task_kind": task_kind,
            "outcome": outcome,
            "reviewer": reviewer,
            "reason": reason[:500] if isinstance(reason, str) and reason else None,
            "source": source,
            "model": model or (match.get("model") if match else None),
            "effective_effort": effective_effort or (match.get("effective_effort") if match else None),
            "task_profile": task_profile or (match.get("task_profile") if match else None),
            "task_id": task_id or (match.get("task_id") if match else None),
            "source_attempt_id": match.get("attempt_id") if match else None,
        }
        _append_event(path, event)


def attempt_is_open(attempt_id: str) -> bool:
    """Return True when a dispatch attempt has a start event but no finish event yet."""
    if not isinstance(attempt_id, str) or not attempt_id:
        return False
    with _ledger_lock() as path:
        events = _read_events(path)
    return _is_open(events, attempt_id)


def _is_open(events, attempt_id: str) -> bool:
    started = False
    for event in events:
        if not isinstance(event, dict) or event.get("attempt_id") != attempt_id:
            continue
        if event.get("phase") == "start":
            started = True
        elif event.get("phase") == "finish":
            return False
    return started


def ledger_snapshot(day: str | None = None) -> dict[str, list[dict[str, Any]]]:
    with _ledger_lock() as path:
        events = _read_events(path)
    acceptances = [
        event for event in events
        if isinstance(event, dict)
        and (event.get("kind") == "acceptance" or event.get("phase") == "acceptance")
        and (day is None or event.get("day") == day)
    ]
    return {
        "attempts": _merge_attempts(events, day),
        "acceptances": acceptances,
    }


def budget_status(team: dict[str, Any] | None = None, day: str | None = None) -> dict[str, Any]:
    data = _load_team_for(team)
    target_day = day or today()
    limits = data.get("budget") if isinstance(data.get("budget"), dict) else {}
    summary = summarize(target_day)
    totals = summary["totals"]
    remaining: dict[str, int] = {}
    for key, used_key in (
        ("daily_calls", "calls"),
        ("daily_input_tokens", "input_tokens"),
        ("daily_output_tokens", "output_tokens"),
    ):
        cap = limits.get(key)
        if isinstance(cap, int):
            remaining[used_key] = max(0, cap - totals[used_key])
    return {
        "ok": True,
        "day": target_day,
        "enforce": bool(limits.get("enforce", False)),
        "limits": limits,
        "summary": summary,
        "remaining": remaining,
    }


def validate_budget_config(budget: Any, members: dict[str, Any]) -> None:
    if budget is None:
        return
    if not isinstance(budget, dict):
        raise ValueError("budget must be an object")
    unknown = set(budget) - _BUDGET_KEYS
    if unknown:
        raise ValueError(f"budget: unknown keys {sorted(unknown)}")
    if "enforce" in budget and not isinstance(budget["enforce"], bool):
        raise ValueError("budget.enforce must be a boolean")
    for key in ("daily_calls", "daily_input_tokens", "daily_output_tokens"):
        if key in budget:
            value = budget[key]
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"budget.{key} must be a positive integer or null")
    for key in _MEMBER_CAP_KEYS:
        if key not in budget:
            continue
        table = budget[key]
        if not isinstance(table, dict):
            raise ValueError(f"budget.{key} must be an object")
        for member, cap in table.items():
            if member not in members:
                raise ValueError(f"budget.{key}: unknown member {member!r}")
            if type(cap) is not int or cap <= 0:
                raise ValueError(f"budget.{key}.{member} must be a positive integer")
