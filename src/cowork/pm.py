"""Goal-level view of the existing dispatch ledger. No separate job database."""
from __future__ import annotations

import re
from . import budget, gate, quota
from .config import ROOT, load_team, resolve_active_pm
from .taxonomy import TASK_SPECS, TaskKind


def configure(parser):
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("start", "board", "reject"):
        sub = actions.add_parser(name)
        sub.add_argument("--task-id", required=name != "board")
        sub.add_argument("--json", action="store_true")
        if name == "start":
            sub.add_argument("--task-kind", choices=gate.get_kinds(), required=True)
            for field in ("goal", "scope", "deliverable", "verify", "stop", "author", "reviewer"):
                sub.add_argument("--" + field, required=True)
        if name == "reject":
            sub.add_argument("--attempt-id", required=True)
            sub.add_argument("--reason", required=True)


def start(args):
    team = load_team()
    roles = gate.check_role(args.author, args.reviewer, team=team)
    active = quota.list_cooldowns(prune=False)["active"]
    for key in ("author", "reviewer"):
        if roles[key] in active and roles[key] != roles["pm"]:
            raise ValueError(f"{roles[key]} 冷却中，请调整分工")
    contract = TASK_SPECS[TaskKind(args.task_kind)].contract
    fields = [("业务目标", args.goal), ("范围与禁止项", args.scope), ("产物", args.deliverable),
              ("验收标准", args.verify), ("停止与升级条件", args.stop)]
    if not all(value.strip() for _, value in fields):
        raise ValueError("任务卡不能留空")
    folder = ROOT / "tasks" / args.task_id
    if folder.parent.is_symlink():
        raise ValueError("拒绝软链任务目录")
    folder.mkdir(parents=True, exist_ok=False)
    brief = [f"# {args.task_id}", args.task_kind,
             f"PM {roles['pm']} · 主写 {roles['author']} · 复核 {roles['reviewer']}"]
    brief.extend(f"## {key}\n{value}" for key, value in fields)
    brief.append("## 类型要求\n" + "、".join(contract.deliverables) + "。 " + contract.verification)
    (folder / "brief.md").write_text("\n\n".join(brief) + "\n", encoding="utf-8")
    (folder / "thread.md").write_text(f"已建卡，待派单。沿用 task_id={args.task_id}。\n", encoding="utf-8")
    return dict(roles, task_id=args.task_id, brief=str(folder / "brief.md"), status="planned")


def board(snapshot, task_id=None):
    decisions = {a["source_attempt_id"]: a for a in snapshot["acceptances"] if a.get("source_attempt_id")}
    groups = {}
    for row in snapshot["attempts"]:
        key = row.get("task_id")
        if key and (not task_id or task_id == key):
            groups.setdefault(key, []).append(row)
    for path in (ROOT / "tasks").glob("*/thread.md"):
        if (not task_id or path.parent.name == task_id) and not path.is_symlink() and not path.parent.is_symlink():
            with path.open(encoding="utf-8", errors="replace") as f:
                if f.read(12).startswith("已建卡，待派单"):
                    groups.setdefault(path.parent.name, [])
    result = []
    for key, rows in groups.items():
        calls = [r for r in rows if not r.get("cached")]
        last = calls[-1] if calls else (rows[-1] if rows else {})
        state = last.get("outcome", "planned")
        decision = decisions.get(last.get("attempt_id"), {})
        if state == "ok":
            state = {"passed": "review_passed", "failed": "rework"}.get(decision.get("outcome"), "needs_review")
        elif state in ("error", "timeout", "stopped") and len(calls) >= 2 and all(
                r["outcome"] in ("error", "timeout", "stopped") for r in calls[-2:]):
            state = "pm_intervention"
        result.append(dict(task_id=key, status=state, member=last.get("member"),
                           open_attempts=[r["attempt_id"] for r in calls if r["outcome"] == "running"],
                           attempt_id=last.get("attempt_id"), calls=len(calls), cache_hits=len(rows)-len(calls),
                           failed_reviews=sum(decisions.get(r["attempt_id"], {}).get("outcome") == "failed" for r in calls),
                           reason=decision.get("reason"), estimated=any(r.get("estimated") for r in calls),
                           input_tokens=sum(r.get("input_tokens", 0) for r in calls),
                           output_tokens=sum(r.get("output_tokens", 0) for r in calls)))
    return result


def run(args):
    if args.task_id is not None and not re.fullmatch(r"[\w-][\w.-]{0,159}", args.task_id):
        raise ValueError("任务编号只能包含文字、数字、点、下划线和连字符")
    if args.action == "start":
        return start(args)
    snap = budget.ledger_snapshot()
    if args.action == "reject":
        row = next((r for r in snap["attempts"] if r["attempt_id"] == args.attempt_id
                    and r["task_id"] == args.task_id), None)
        if not row or row["outcome"] != "ok" or row.get("cached") or not args.reason.strip():
            raise ValueError("需要同一任务的成功执行记录和明确的返修意见")
        pm = resolve_active_pm()
        gate.check_role(row["member"], pm)
        budget.record_acceptance(member=row["member"], task_kind=row["task_kind"], task_id=args.task_id,
                                 attempt_id=args.attempt_id, reviewer=pm, outcome="failed",
                                 reason=args.reason, source="pm.reject", require_match=True)
        snap = budget.ledger_snapshot()
    return {"ok": True, "pm": resolve_active_pm(), "tasks": board(snap, args.task_id)}
