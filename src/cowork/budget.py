"""Dispatch usage ledger with optional budget enforcement.

Dispatches record start and finish events under the same attempt id. Summaries
merge the pair for call and token accounting. When budget enforcement is
enabled, a start event also reserves the call against the daily budget.
"""

from __future__ import annotations

import copy
import fcntl
import io
import json
import logging
import os
import stat
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime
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


def _parse_event_line(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(raw, str):
        text = raw
    else:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        event = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return event if isinstance(event, dict) else None


def _parse_events_data(data: bytes | str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if isinstance(data, str):
        segments = data.split("\n")
        trailing_newline = data.endswith("\n")
    else:
        segments = data.split(b"\n")
        trailing_newline = data.endswith(b"\n")
    lines = segments[:-1] if segments else []
    trailing = None if trailing_newline else (segments[-1] if segments else None)
    for raw_line in lines:
        event = _parse_event_line(raw_line)
        if event is not None:
            events.append(event)
    if trailing is not None:
        # Keep a valid JSON object without a trailing newline (test fixtures),
        # but safely ignore truncated UTF-8/JSON half lines.
        event = _parse_event_line(trailing)
        if event is not None:
            events.append(event)
    return events


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        with path.open("rb") as handle:
            if isinstance(handle, io.TextIOBase):
                # Tolerate test doubles that return a text wrapper regardless of
                # the requested binary mode, while skipping undecodable tails.
                while True:
                    try:
                        line = handle.readline()
                    except UnicodeError:
                        break
                    except OSError as exc:
                        logger.warning("usage ledger read failed path=%s err=%s", path, exc)
                        break
                    if not line:
                        break
                    event = _parse_event_line(line)
                    if event is not None:
                        events.append(event)
                return events
            data = handle.read()
            if isinstance(data, (bytes, bytearray, str)):
                return _parse_events_data(data)
            return []
    except (OSError, UnicodeError) as exc:
        logger.warning("usage ledger read failed path=%s err=%s", path, exc)
    return events


_REAL_READ_EVENTS = _read_events
_LEDGER_CACHE_LOCK = threading.Lock()
_LEDGER_CACHE: dict[tuple[str, str], tuple[tuple[int, int, int], dict[str, list[dict[str, Any]]]]] = {}


def _ledger_stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _invalidate_ledger_cache(path: Path) -> None:
    prefix = str(path)
    with _LEDGER_CACHE_LOCK:
        for key in [k for k in _LEDGER_CACHE if k[0] == prefix]:
            _LEDGER_CACHE.pop(key, None)


def _append_event(path: Path, event: dict[str, Any]) -> None:
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    _invalidate_ledger_cache(path)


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
    cached = pick((
        "cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens",
        "cacheRead", "cacheReadTokens", "cached_tokens",
    ))
    output_tokens = pick(("output_tokens", "outputTokens", "completion_tokens", "output"))
    net_semantics = (
        any(key in usage for key in (
            "cacheRead", "cacheReadTokens", "cache_read_input_tokens", "cache_read_tokens",
        ))
        or usage.get("_input_excludes_cache") is True
        or (
            input_tokens is not None
            and cached is not None
            and cached > input_tokens
        )
        or (input_tokens is None and cached is not None)
    )
    if input_tokens is not None or cached is not None:
        raw_input = input_tokens if input_tokens is not None else 0
        if net_semantics:
            # Pi/DeepSeek/Claude report uncached input separately from cache reads.
            result["input_tokens"] = raw_input + (cached or 0)
            result["uncached_input_tokens"] = raw_input
        else:
            # Codex/OpenAI already include cached tokens inside input_tokens.
            result["input_tokens"] = raw_input
            result["uncached_input_tokens"] = max(0, raw_input - (cached or 0))
    if cached is not None:
        result["cached_input_tokens"] = cached
    if output_tokens is not None:
        result["output_tokens"] = output_tokens
    return result


def infer_attempt_role(row: dict[str, Any]) -> str:
    """Classify ledger rows as author work or reviewer/audit work."""
    if not isinstance(row, dict):
        return "author"
    role = row.get("role")
    if role in ("author", "reviewer"):
        return role
    if (
        row.get("worker") in ("codex_ro", "deepseek_ro")
        or row.get("task_kind") in ("doc_review", "second_opinion")
        or row.get("source") in ("dispatch_deepseek", "codex_review")
    ):
        return "reviewer"
    return "author"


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
                "ts": event.get("ts"),
                "day": event.get("day"),
                "member": event.get("member") or "unknown",
                "worker": event.get("worker"),
                "model": event.get("model"),
                "task_kind": event.get("task_kind"),
                "task_profile": event.get("task_profile"),
                "task_id": event.get("task_id"),
                "session_id": event.get("session_id"),
                "source": event.get("source"),
                "role": event.get("role"),
                "pid": event.get("pid"),
                "requested_effort": event.get("requested_effort"),
                "effective_effort": event.get("effective_effort"),
                "effort_clamped": event.get("effort_clamped"),
                "route_reason": event.get("route_reason"),
                "prompt_chars": int(event.get("prompt_chars") or 0),
                "output_chars": int(event.get("output_chars") or 0),
                "input_tokens": int(event.get("input_tokens") or 0),
                "cached_input_tokens": int(event.get("cached_input_tokens") or 0),
                "uncached_input_tokens": int(event.get("uncached_input_tokens") or 0),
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
            if event.get("uncached_input_tokens") is not None:
                current["uncached_input_tokens"] = int(event["uncached_input_tokens"])
            if event.get("role") in ("author", "reviewer") and current.get("role") is None:
                current["role"] = event["role"]
        else:
            # Older/flat event without phases: last event wins for outcome fields.
            for key in ("outcome", "output_chars", "output_tokens", "duration_ms", "error"):
                if event.get(key) is not None:
                    current[key] = event[key]
            if event.get("role") in ("author", "reviewer") and current.get("role") is None:
                current["role"] = event["role"]
    rows = [attempts[attempt_id] for attempt_id in order]
    if day is not None:
        rows = [row for row in rows if row.get("day") == day]
    return rows


def _zero_totals() -> dict[str, int]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 0,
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
                "uncached_input_tokens": 0,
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
        totals["uncached_input_tokens"] += int(row.get("uncached_input_tokens") or 0)
        totals["output_tokens"] += int(row.get("output_tokens") or 0)
        if row.get("estimated"):
            totals["estimated_calls"] += 1
        member_row["calls"] += 1
        member_row["input_tokens"] += int(row.get("input_tokens") or 0)
        member_row["output_tokens"] += int(row.get("output_tokens") or 0)
        member_row["cached_input_tokens"] += int(row.get("cached_input_tokens") or 0)
        member_row["uncached_input_tokens"] += int(row.get("uncached_input_tokens") or 0)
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


def summarize(
    day: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    target_day = day or today()
    if snapshot is None:
        scoped = ledger_snapshot(target_day)
        attempts = scoped.get("attempts") if isinstance(scoped, Mapping) else []
        acceptances = scoped.get("acceptances") if isinstance(scoped, Mapping) else []
    else:
        raw_attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
        raw_acceptances = snapshot.get("acceptances") if isinstance(snapshot, Mapping) else None
        attempts = [
            row for row in (raw_attempts if isinstance(raw_attempts, list) else [])
            if isinstance(row, Mapping) and row.get("day") == target_day
        ]
        acceptances = [
            event for event in (raw_acceptances if isinstance(raw_acceptances, list) else [])
            if isinstance(event, Mapping) and event.get("day") == target_day
        ]
    summary = _summarize_attempts(attempts, target_day)
    summary["acceptance"] = _summarize_acceptances(acceptances, target_day)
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
    role: str | None = None,
) -> str:
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    prompt_chars = int(prompt_chars or 0)
    if role not in (None, "author", "reviewer"):
        raise ValueError("role 必须是 'author'、'reviewer' 或 None")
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
        "role": role,
        "pid": os.getpid(),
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
    if "uncached_input_tokens" in normalized:
        event["uncached_input_tokens"] = normalized["uncached_input_tokens"]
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


def _parse_event_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    return None


def _pid_is_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OverflowError:
        return False
    except OSError:
        # Unknown error: conservatively treat the process as still alive.
        return True
    return True


def reconcile_stale_attempts(max_age_sec: float = 7200, dry_run: bool = False) -> int:
    """Append aborted finish events for orphaned running attempts (append-only)."""
    if (
        isinstance(max_age_sec, bool)
        or not isinstance(max_age_sec, (int, float))
        or max_age_sec < 0
    ):
        raise ValueError("max_age_sec 必须是非负数")
    from . import sessions as session_store

    now = _now()
    reconciled = 0
    with _ledger_lock() as path:
        events = _read_events(path)
        rows = _merge_attempts(events)
        for row in rows:
            if row.get("outcome") != "running":
                continue
            started_ts = _parse_event_ts(row.get("ts"))
            if started_ts is None or now - started_ts <= max_age_sec:
                continue
            pid = row.get("pid")
            has_pid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
            if has_pid and _pid_is_alive(pid):
                continue
            try:
                active_lock = session_store.has_active_dispatch_lock(
                    task_id=row.get("task_id"),
                    worker=row.get("worker"),
                    session_id=row.get("session_id"),
                )
            except Exception as exc:
                logger.warning(
                    "reconcile active lock probe failed attempt=%s err=%s",
                    row.get("attempt_id"), exc,
                )
                continue
            if active_lock:
                continue
            if not has_pid and max_age_sec < 300:
                # Legacy rows without a pid cannot be confirmed orphaned quickly.
                continue
            attempt_id = row.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                continue
            reconciled += 1
            if dry_run:
                continue
            _append_event(path, {
                "ts": _iso(),
                "day": row.get("day") or today(),
                "attempt_id": attempt_id,
                "phase": "finish",
                "outcome": "aborted",
                "error": "stale_running_reconciled",
            })
    return reconciled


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


def _fallback_ledger_snapshot(
    path: Path,
    day: str | None,
) -> dict[str, list[dict[str, Any]]]:
    try:
        with _ledger_lock() as locked:
            events = _read_events(locked)
    except OSError:
        # Read-only ledger directories cannot create the lock file. Reading the
        # append-only JSONL directly still preserves the fallback contract.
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


def _filter_snapshot_by_task(
    snapshot: dict[str, list[dict[str, Any]]],
    task_id: str,
) -> dict[str, list[dict[str, Any]]]:
    attempts = [a for a in snapshot["attempts"] if a.get("task_id") == task_id]
    ids = {a["attempt_id"] for a in attempts if a.get("attempt_id")}
    acceptances = [
        a for a in snapshot["acceptances"]
        if a.get("task_id") == task_id
        or (not a.get("task_id") and a.get("source_attempt_id") in ids)
    ]
    return {"attempts": attempts, "acceptances": acceptances}


def ledger_snapshot(
    day: str | None = None,
    *,
    task_id: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    path = ledger_path()
    cache_key = (str(path), day or "")
    use_cache = _read_events is _REAL_READ_EVENTS
    stat_key = _ledger_stat_key(path) if use_cache else None
    if use_cache and stat_key is not None:
        with _LEDGER_CACHE_LOCK:
            cached = _LEDGER_CACHE.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                snap = copy.deepcopy(cached[1])
                return _filter_snapshot_by_task(snap, task_id) if task_id is not None else snap
    snap = _fallback_ledger_snapshot(path, day)
    if use_cache and stat_key is not None:
        post_stat = _ledger_stat_key(path)
        if post_stat is not None and post_stat == stat_key:
            with _LEDGER_CACHE_LOCK:
                if len(_LEDGER_CACHE) > 32:
                    _LEDGER_CACHE.clear()
                _LEDGER_CACHE[cache_key] = (post_stat, copy.deepcopy(snap))
    return _filter_snapshot_by_task(snap, task_id) if task_id is not None else snap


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
