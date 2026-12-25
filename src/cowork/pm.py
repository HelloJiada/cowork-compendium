"""Goal-level view of the existing dispatch ledger. No separate job database."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from . import budget, gate, quota
from .config import ROOT, load_team, resolve_active_pm
from .taxonomy import TASK_SPECS, TaskKind


def configure(parser):
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("start", "board", "reject", "export-thread"):
        sub = actions.add_parser(name)
        sub.add_argument("--task-id", required=name != "board")
        sub.add_argument("--json", action="store_true")
        if name == "start":
            sub.add_argument("--task-kind", choices=gate.get_kinds(), required=True)
            for field in ("goal", "scope", "deliverable", "verify", "stop", "author", "reviewer"):
                sub.add_argument("--" + field, required=True)
        if name == "export-thread":
            sub.add_argument("--out", type=Path, help="原子写入 Markdown，默认输出到标准输出")
        if name == "reject":
            sub.add_argument("--attempt-id", required=True)
            sub.add_argument("--reason", required=True)
            sub.add_argument(
                "--reviewer",
                help="真实跨家族复核人；默认自动读取任务卡 brief.md 声明的复核人，无任务卡时回落当前 PM",
            )


def _brief_reviewer(task_id: str) -> str | None:
    """Safely extract the declared reviewer from tasks/<task_id>/brief.md."""
    brief = ROOT / "tasks" / task_id / "brief.md"
    if (
        brief.parent.parent.is_symlink()
        or brief.parent.is_symlink()
        or brief.is_symlink()
        or not brief.is_file()
    ):
        return None
    try:
        lines = brief.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    non_empty = [line for line in lines if line.strip()]
    candidates = [non_empty[2]] if len(non_empty) >= 3 else []
    candidates.extend(non_empty[:5])
    for line in candidates:
        match = re.search(r"复核\s+([\w-]+)", line)
        if match:
            return match.group(1)
    return None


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
    return dict(roles, task_id=args.task_id, brief=str(folder / "brief.md"), status="planned")


def board(snapshot, task_id=None):
    decisions = {a["source_attempt_id"]: a for a in snapshot["acceptances"] if a.get("source_attempt_id")}
    groups = {}
    for row in snapshot["attempts"]:
        key = row.get("task_id")
        if key and (not task_id or task_id == key):
            groups.setdefault(key, []).append(row)
    for folder in (ROOT / "tasks").glob("*"):
        if (task_id and folder.name != task_id) or folder.is_symlink() or not folder.is_dir():
            continue
        for name in ("brief.md", "thread.md"):
            path = folder / name
            if not path.is_symlink() and path.is_file():
                groups.setdefault(folder.name, [])
                break
    result = []
    for key, rows in groups.items():
        calls = [r for r in rows if not r.get("cached")]
        work_calls = [r for r in calls if budget.infer_attempt_role(r) == "author"]
        if not work_calls:
            work_calls = calls
        last = work_calls[-1] if work_calls else (rows[-1] if rows else {})
        state = last.get("outcome", "planned")
        decision = decisions.get(last.get("attempt_id"), {})
        if state == "ok":
            state = {"passed": "review_passed", "failed": "rework"}.get(decision.get("outcome"), "needs_review")
        elif state in ("error", "timeout", "stopped") and len(work_calls) >= 2 and all(
                r["outcome"] in ("error", "timeout", "stopped") for r in work_calls[-2:]):
            state = "pm_intervention"
        result.append(dict(task_id=key, status=state, member=last.get("member"),
                           open_attempts=[r["attempt_id"] for r in calls if r["outcome"] == "running"],
                           attempt_id=last.get("attempt_id"), calls=len(calls), cache_hits=len(rows)-len(calls),
                           failed_reviews=sum(
                               decisions.get(r["attempt_id"], {}).get("outcome") == "failed"
                               for r in work_calls
                           ),
                           reason=decision.get("reason"), estimated=any(r.get("estimated") for r in calls),
                           input_tokens=sum(r.get("input_tokens", 0) for r in calls),
                           output_tokens=sum(r.get("output_tokens", 0) for r in calls)))
    return result


def _table(headers, rows):
    def line(values):
        cells = [str(v if v is not None else "—").replace("|", r"\|").replace("\n", "<br>")
                 for v in values]
        return "| " + " | ".join(cells) + " |"

    return [line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)]


def export_thread(task_id, snapshot, out=None):
    brief = ROOT / "tasks" / task_id / "brief.md"
    if brief.parent.parent.is_symlink() or brief.parent.is_symlink() or not gate.evidence(brief):
        raise ValueError("缺少有效的 brief.md 或任务路径为软链")
    attempts = []
    ids = set()
    for row in snapshot["attempts"]:
        if row.get("task_id") != task_id:
            continue
        ids.add(row["attempt_id"])
        inputs = row.get("input_tokens") or 0
        cached = row.get("cached_input_tokens") or 0
        net = row.get("uncached_input_tokens")
        complete = net is not None and inputs == net + cached
        attempts.append((row.get("ts"), row["attempt_id"], row.get("member"),
                         budget.infer_attempt_role(row), row.get("model"), row.get("outcome"),
                         "估算" if row.get("estimated") else "实测", inputs, cached,
                         net if complete else None, row.get("output_tokens"),
                         f"{cached / inputs:.2%}" if inputs and complete else "—"))
    reviews = [(r.get("ts"), r.get("source_attempt_id"), r.get("reviewer"), r.get("outcome"),
                r.get("reason")) for r in snapshot["acceptances"]
               if r.get("task_id") == task_id or
               (not r.get("task_id") and r.get("source_attempt_id") in ids)]
    content = "\n".join([
        brief.read_text(encoding="utf-8").rstrip(), "", "## 派单记录（token）", "",
        *_table(("时间", "尝试 ID", "成员", "角色", "模型", "状态", "用量", "输入",
                 "缓存输入", "净输入", "输出", "缓存率"), attempts),
        "", "## 验收与返修", "",
        *_table(("时间", "尝试 ID", "验收人", "结果", "意见"), reviews), "",
    ])
    if out is None:
        return {"ok": True, "task_id": task_id, "content": content}

    path = Path(out)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("输出路径不能是软链")
    if path.exists() and (not path.is_file() or path.samefile(brief)):
        raise ValueError("输出必须是常规文件且不得覆盖任务卡")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(content)
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"ok": True, "task_id": task_id, "out": str(path)}


def run(args):
    if args.task_id is not None and not re.fullmatch(r"[\w-][\w.-]{0,159}", args.task_id):
        raise ValueError("任务编号只能包含文字、数字、点、下划线和连字符")
    if args.action == "start":
        return start(args)
    snap = budget.ledger_snapshot()
    if args.action == "export-thread":
        return export_thread(args.task_id, snap, args.out)
    if args.action == "reject":
        row = next((r for r in snap["attempts"] if r["attempt_id"] == args.attempt_id
                    and r["task_id"] == args.task_id), None)
        if row and budget.infer_attempt_role(row) == "reviewer":
            raise ValueError("不能对复核尝试执行 pm reject，请传入作者尝试的 attempt_id")
        if not row or row["outcome"] != "ok" or row.get("cached") or not args.reason.strip():
            raise ValueError("需要同一任务的成功执行记录和明确的返修意见")
        pm = resolve_active_pm()
        effective_reviewer = args.reviewer or _brief_reviewer(args.task_id) or pm
        roles = gate.check_role(row["member"], effective_reviewer)
        budget.record_acceptance(member=row["member"], task_kind=row["task_kind"], task_id=args.task_id,
                                 attempt_id=args.attempt_id, reviewer=roles["reviewer"], outcome="failed",
                                 reason=args.reason, source="pm.reject", require_match=True)
        snap = budget.ledger_snapshot()
    return {"ok": True, "pm": resolve_active_pm(required=False), "tasks": board(snap, args.task_id)}
