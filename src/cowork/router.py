"""Read-only route diagnostics and task-level cost and acceptance reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import budget
from .config import load_team, resolve_member_id
from .taxonomy import (
    EFFORT_ORDER,
    TaskKind,
    effort_rank,
    get_model_capability,
    resolve_effort_with_clamp,
)


def _member_config(team: dict[str, Any], member: str) -> tuple[str, dict[str, Any]]:
    try:
        canonical = resolve_member_id(member, team)
    except ValueError:
        raise ValueError(f"未知成员: {member!r}") from None
    cli = ((team.get("members") or {}).get(canonical) or {}).get("cli")
    if not isinstance(cli, dict):
        raise ValueError(f"成员 {member!r} 没有 CLI 路由配置")
    return canonical, cli


def _task_model(cli: dict[str, Any], task_kind: str) -> str:
    if task_kind == TaskKind.DETERMINISTIC.value:
        raise ValueError("固定工作请使用本地脚本 local_script，不派模型")
    model = (
        (cli.get("model_by_task_kind") or {}).get(task_kind)
        or cli.get("default_model")
        or cli.get("fixed_model")
    )
    if not isinstance(model, str) or not model:
        raise ValueError(f"成员未配置任务 {task_kind!r} 的模型")
    return model


def effort_ladder(team: dict[str, Any], member: str, task_kind: str, model: str | None = None) -> list[str]:
    _, cli = _member_config(team, member)
    selected = model or _task_model(cli, task_kind)
    cap = get_model_capability(selected)
    if not cap.reasoning:
        return []
    allowed = cli.get("worker_effort_levels", cli.get("effort_levels", ()))
    return [
        level for level in EFFORT_ORDER
        if level in cap.supported_effort_levels and level in allowed
    ]


def quality_matrix(
    team: dict[str, Any] | None = None,
    *,
    member: str | None = None,
    task_kind: str | None = None,
    day: str | None = None,
) -> list[dict[str, Any]]:
    data = team or load_team()
    target_member = None
    if member is not None:
        try:
            target_member = resolve_member_id(member, data)
        except ValueError:
            target_member = member
    return _quality_rows(budget.ledger_snapshot(day), target_member, task_kind)


def _quality_rows(snapshot, target_member=None, task_kind=None, *, by_effort=True):
    def group(row):
        effort = (row.get("effective_effort") or "") if by_effort else ""
        return row.get("member"), row.get("task_kind"), effort

    rows: dict[tuple[Any, Any, str], dict[str, Any]] = {}

    def ensure(key: tuple[Any, Any, str]) -> dict[str, Any]:
        if key not in rows:
            rows[key] = {
                "member": key[0],
                "task_kind": key[1],
                "effective_effort": key[2] or None,
                "attempts": 0,
                "ok": 0,
                "error": 0,
                "timeout": 0,
                "acceptance_passed": 0,
                "acceptance_failed": 0,
            }
        return rows[key]

    for attempt in snapshot["attempts"]:
        if attempt.get("cached"):
            continue
        row = ensure(group(attempt))
        row["attempts"] += 1
        outcome = attempt.get("outcome") or "unknown"
        if outcome == "ok":
            row["ok"] += 1
        elif outcome == "timeout":
            row["timeout"] += 1
        elif outcome in ("error", "failed", "spawn_error"):
            row["error"] += 1

    for source, acceptance in _decisions(snapshot):
        row = ensure(group(source))
        if acceptance.get("outcome") == "passed":
            row["acceptance_passed"] += 1
        elif acceptance.get("outcome") == "failed":
            row["acceptance_failed"] += 1

    result = []
    for row in rows.values():
        total = row["acceptance_passed"] + row["acceptance_failed"]
        row["acceptance_rate"] = round(row["acceptance_passed"] / total, 4) if total else None
        if target_member is not None and row["member"] != target_member:
            continue
        if task_kind is not None and row["task_kind"] != task_kind:
            continue
        if not by_effort:
            del row["effective_effort"]
        result.append(row)
    result.sort(key=lambda row: (
        str(row["member"]),
        str(row["task_kind"]),
        effort_rank(row["effective_effort"]) if row.get("effective_effort") in EFFORT_ORDER else 99,
    ))
    return result


def recommend_route(
    team: dict[str, Any] | None = None,
    member: str = "",
    task_kind: str = "",
    *,
    explicit_effort: str | None = None,
    allow_adaptive: bool = False,
) -> dict[str, Any]:
    data = team or load_team()
    canonical, cli = _member_config(data, member)
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("task_kind 必须是非空字符串")
    model = _task_model(cli, task_kind)
    cap = get_model_capability(model)
    ladder = effort_ladder(data, canonical, task_kind, model)
    if not cap.reasoning:
        if explicit_effort is not None:
            raise ValueError(f"模型 {model} 为非推理模型，不支持指定思考深度")
        effort, clamped_from, reason = None, None, "non_reasoning"
    else:
        allowed = tuple(cli.get("worker_effort_levels", cli.get("effort_levels", ())))
        requested = (
            explicit_effort
            if explicit_effort is not None
            else (cli.get("effort_by_task_kind") or {}).get(task_kind) or cli.get("default_effort")
        )
        effort, clamped_from = resolve_effort_with_clamp(cap, requested, allowed)
        reason = "explicit" if explicit_effort is not None else "preset"
        if clamped_from:
            reason = f"clamped:{clamped_from}->{effort}"

    history = quality_matrix(data, member=canonical, task_kind=task_kind)
    # allow_adaptive is retained for callers. History never changes the preset.
    index = ladder.index(effort) if effort in ladder else -1
    next_effort = ladder[index + 1] if 0 <= index < len(ladder) - 1 else None
    return {
        "ok": True,
        "member": canonical,
        "model": model,
        "task_kind": task_kind,
        "effort": effort,
        "clamped_from": clamped_from,
        "ladder": ladder,
        "next_effort": next_effort,
        "reason": reason,
        "history": history,
    }


def _decisions(snapshot):
    """Only count a decision once, against its matching execution."""
    attempt_meta = {a["attempt_id"]: a for a in snapshot["attempts"]
                    if a.get("attempt_id") and not a.get("cached")}
    seen = set()
    for acceptance in snapshot["acceptances"]:
        aid = acceptance.get("source_attempt_id")
        source = attempt_meta.get(aid)
        if not source or aid in seen or acceptance.get("outcome") not in ("passed", "failed"):
            continue
        if (
            acceptance.get("outcome") == "failed"
            and budget.infer_attempt_role(source) == "reviewer"
        ):
            # Reviewer audits finding bugs must never penalize the author's route.
            continue
        if any(acceptance.get(k) is not None and acceptance[k] != source.get(k)
               for k in ("member", "task_kind", "task_id")):
            continue
        if source.get("outcome") in ("running", "stopped", "timeout"):
            continue
        if acceptance.get("outcome") == "passed" and source.get("outcome") != "ok":
            continue
        seen.add(aid)
        yield source, acceptance


def cost_efficiency_report(
    day: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Count all scoped calls, including review and rework, per delivered goal."""
    if snapshot is None:
        scoped_snapshot = budget.ledger_snapshot(day)
    elif day is None:
        scoped_snapshot = snapshot
    else:
        raw_attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
        raw_acceptances = snapshot.get("acceptances") if isinstance(snapshot, Mapping) else None
        scoped_snapshot = {
            "attempts": [
                row for row in (raw_attempts if isinstance(raw_attempts, list) else [])
                if isinstance(row, Mapping) and row.get("day") == day
            ],
            "acceptances": [
                event for event in (raw_acceptances if isinstance(raw_acceptances, list) else [])
                if isinstance(event, Mapping) and event.get("day") == day
            ],
        }
    attempts = scoped_snapshot.get("attempts") if isinstance(scoped_snapshot, Mapping) else []
    acceptances = scoped_snapshot.get("acceptances") if isinstance(scoped_snapshot, Mapping) else []
    calls = [a for a in (attempts if isinstance(attempts, list) else [])
             if a.get("task_id") and not a.get("cached")]
    scoped = {"attempts": calls, "acceptances": acceptances if isinstance(acceptances, list) else []}
    tasks = {a["task_id"] for a in calls}
    passed, failed = set(), set()
    rework = 0
    for attempt, decision in _decisions(scoped):
        if decision["outcome"] == "passed":
            passed.add(attempt["task_id"])
        else:
            failed.add(attempt["task_id"])
            rework += 1

    def total(field):
        return sum(a.get(field) or 0 for a in calls)

    first = len(passed - failed)
    inputs = total("input_tokens")
    cached = total("cached_input_tokens")
    net = total("uncached_input_tokens")
    return {
        "ok": True,
        "day": day,
        "total_tasks": len(tasks),
        "passed_tasks": len(passed),
        "first_pass_tasks": first,
        "first_pass_rate": round(first / len(passed), 4) if passed else 0,
        "avg_rework_rounds": round(rework / len(tasks), 4) if tasks else 0,
        "total_calls": len(calls),
        "estimated_calls": sum(bool(a.get("estimated")) for a in calls),
        "incomplete_input_calls": sum(
            (a.get("input_tokens") or 0) != (a.get("cached_input_tokens") or 0) + (a.get("uncached_input_tokens") or 0)
            for a in calls
        ),
        "total_input_tokens": inputs,
        "total_uncached_input_tokens": net,
        "total_cached_input_tokens": cached,
        "total_output_tokens": total("output_tokens"),
        "avg_uncached_input_per_passed_task": round(net / len(passed), 2) if passed else 0,
        "cache_hit_ratio": round(cached / inputs, 4) if inputs else 0,
        "quality_matrix": _quality_rows(scoped, by_effort=False),
    }
