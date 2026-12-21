"""Evidence-based route recommendation and escalation ladder.

Combines the code capability table with usage/acceptance history in the ledger.
Cold start keeps the configured preset; only measured acceptance outcomes may
move the effort one step down (stable acceptance) or up (failed without pass).
"""

from __future__ import annotations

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
    snapshot = budget.ledger_snapshot(day)
    rows: dict[tuple[Any, Any, str], dict[str, Any]] = {}
    attempt_meta: dict[str, dict[str, Any]] = {}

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
        attempt_id = attempt.get("attempt_id")
        if isinstance(attempt_id, str):
            attempt_meta[attempt_id] = attempt
        key = (attempt.get("member"), attempt.get("task_kind"), attempt.get("effective_effort") or "")
        row = ensure(key)
        row["attempts"] += 1
        outcome = attempt.get("outcome") or "unknown"
        if outcome == "ok":
            row["ok"] += 1
        elif outcome == "timeout":
            row["timeout"] += 1
        elif outcome in ("error", "failed", "spawn_error"):
            row["error"] += 1

    seen = set()
    for acceptance in snapshot["acceptances"]:
        aid = acceptance.get("source_attempt_id")
        source = attempt_meta.get(aid)
        if not source or aid in seen:
            continue
        if any(acceptance.get(k) is not None and acceptance[k] != source.get(k)
               for k in ("member", "task_kind", "task_id")):
            continue
        if source.get("outcome") in ("running", "stopped", "timeout"):
            continue
        if acceptance.get("outcome") == "passed" and source.get("outcome") != "ok":
            continue
        seen.add(aid)
        key = (source.get("member"), source.get("task_kind"), source.get("effective_effort") or "")
        row = ensure(key)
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
        result.append(row)
    result.sort(key=lambda row: (
        str(row["member"]),
        str(row["task_kind"]),
        effort_rank(row["effective_effort"]) if row["effective_effort"] in EFFORT_ORDER else 99,
    ))
    return result


def recommend_route(
    team: dict[str, Any] | None = None,
    member: str = "",
    task_kind: str = "",
    *,
    explicit_effort: str | None = None,
    allow_adaptive: bool = True,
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
    # Fiction prose has a fixed default reasoning policy, independent of acceptance history.
    if canonical == "xiaolongbao" and task_kind == "novel_writing":
        allow_adaptive = False
    if allow_adaptive and explicit_effort is None and effort in ladder:
        stats = next((row for row in history if row["effective_effort"] == effort), None)
        if stats is not None:
            index = ladder.index(effort)
            if (
                stats["acceptance_failed"] > 0
                and stats["acceptance_passed"] == 0
                and index + 1 < len(ladder)
            ):
                effort = ladder[index + 1]
                reason = "escalated: acceptance_failed_without_pass"
            elif (
                stats["acceptance_failed"] == 0
                and stats["acceptance_passed"] >= 3
                and index > 0
            ):
                effort = ladder[index - 1]
                reason = "downshifted: stable_acceptance"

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
