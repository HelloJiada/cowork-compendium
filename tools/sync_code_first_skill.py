#!/usr/bin/env python3
"""Sync team routing metadata from config/team.json into code-first-ops SKILL.md."""

from __future__ import annotations

import argparse
import difflib
import json
from pathlib import Path
from typing import Any

START_MARKER = "<!-- AUTO-GENERATED:TEAM_ROUTING:START -->"
END_MARKER = "<!-- AUTO-GENERATED:TEAM_ROUTING:END -->"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEAM_PATH = REPO_ROOT / "config" / "team.json"
DEFAULT_SKILL_PATH = REPO_ROOT / ".agents" / "skills" / "code-first-ops" / "SKILL.md"


def _format_pm(pm_id: str, members: dict[str, Any]) -> str:
    if not pm_id:
        return "未配置"
    info = members.get(pm_id)
    if isinstance(info, dict) and info.get("name"):
        return f"`{pm_id}`（{info['name']}）"
    return f"`{pm_id}`"


def _format_active_members(members: dict[str, Any], *, tier: str | None = None) -> str:
    items: list[str] = []
    for member_id, info in members.items():
        if not isinstance(info, dict) or info.get("paused") is True:
            continue
        if tier is not None and info.get("tier") != tier:
            continue
        name = str(info.get("name") or "").strip()
        family = str(info.get("family") or "").strip()
        if name and family:
            items.append(f"`{member_id}`（{name} / `{family}`）")
        elif name:
            items.append(f"`{member_id}`（{name}）")
        elif family:
            items.append(f"`{member_id}`（`{family}`）")
        else:
            items.append(f"`{member_id}`")
    return "、".join(items) if items else "无"


def _format_paused_members(members: dict[str, Any]) -> str:
    items: list[str] = []
    for member_id, info in members.items():
        if not isinstance(info, dict) or info.get("paused") is not True:
            continue
        name = str(info.get("name") or "").strip()
        reason = str(info.get("paused_reason") or "").strip()
        if name and reason:
            items.append(f"`{member_id}`（{name}：{reason}）")
        elif name:
            items.append(f"`{member_id}`（{name}）")
        elif reason:
            items.append(f"`{member_id}`（{reason}）")
        else:
            items.append(f"`{member_id}`")
    return "、".join(items) if items else "无"


def _format_low_quota_members(members: dict[str, Any]) -> str:
    items: list[str] = []
    for member_id, info in members.items():
        if not isinstance(info, dict) or info.get("quota_status") != "low":
            continue
        name = str(info.get("name") or "").strip()
        note = str(info.get("quota_note") or "").strip()
        if name and note:
            items.append(f"`{member_id}`（{name}：{note}）")
        elif name:
            items.append(f"`{member_id}`（{name}）")
        elif note:
            items.append(f"`{member_id}`（{note}）")
        else:
            items.append(f"`{member_id}`")
    return "、".join(items) if items else "无"


def _format_pm_direct_author(policies: dict[str, Any], members: dict[str, Any]) -> str:
    direct = policies.get("pm_direct_author_by_main_cli")
    if not isinstance(direct, dict) or not direct:
        return "无"
    grouped: dict[str, list[str]] = {}
    for entry, pm_id in direct.items():
        if not isinstance(entry, str) or not isinstance(pm_id, str):
            continue
        grouped.setdefault(pm_id, []).append(entry)
    items: list[str] = []
    for pm_id, entries in grouped.items():
        info = members.get(pm_id)
        name = str(info.get("name") or "").strip() if isinstance(info, dict) else ""
        entry_text = "/".join(f"`{entry}`" for entry in entries)
        if name:
            items.append(f"`{pm_id}`（{name}，入口 {entry_text}）")
        else:
            items.append(f"`{pm_id}`（入口 {entry_text}）")
    return "、".join(items) if items else "无"


def _format_review_candidates(candidates: list[Any], members: dict[str, Any]) -> str:
    items: list[str] = []
    for candidate in candidates:
        member_id = str(candidate)
        info = members.get(member_id)
        if isinstance(info, dict) and info.get("paused") is True:
            items.append(f"`{member_id}`（暂停）")
        elif isinstance(info, dict) and info.get("quota_status") == "low":
            items.append(f"`{member_id}`（额度偏紧）")
        else:
            items.append(f"`{member_id}`")
    return "、".join(items) if items else "无"


def _format_web_channel_configs(members: dict[str, Any]) -> str:
    items: list[str] = []
    for member_id, info in members.items():
        if not isinstance(info, dict) or info.get("paused") is True:
            continue
        web = info.get("web")
        if not isinstance(web, dict):
            continue
        default_model = str(web.get("default_model") or "").strip()
        default_effort = str(web.get("default_effort") or "").strip()
        worker_levels = web.get("worker_effort_levels") or []
        cap = str(worker_levels[-1]).strip() if isinstance(worker_levels, list) and worker_levels else ""
        fast_label = "开" if web.get("fast_mode") else "关"
        profiles = web.get("task_profiles") if isinstance(web.get("task_profiles"), dict) else {}
        profile_parts: list[str] = []
        for pkey, prow in profiles.items():
            if not isinstance(prow, dict):
                continue
            pmodel = str(prow.get("model") or "").strip()
            peffort = str(prow.get("effort") or "").strip()
            if pkey != "image_default" and pmodel and peffort:
                profile_parts.append(f"`{pkey}`→`{pmodel}`/`{peffort}`")
        summary = f"`{member_id}`（默认 `{default_model}` / `{default_effort}`"
        if cap:
            summary += f"，自动封顶 `{cap}`"
        summary += f"，`Fast` {fast_label}"
        if profile_parts:
            summary += "；分档：" + "、".join(profile_parts)
        summary += "）"
        items.append(summary)
    return "；".join(items)


def _format_skip_policy(policies: dict[str, Any]) -> str:
    allowed = policies.get("skip_member_only_when")
    states = allowed if isinstance(allowed, list) and allowed else ["paused", "cooldown"]
    labels = {"paused": "`paused`（已停用）", "cooldown": "`cooldown`（额度耗尽冷却中）"}
    rendered = " 或 ".join(labels.get(str(s), f"`{s}`") for s in states)
    fix_flag = policies.get("fix_on_error", True)
    suffix = "；遇工具/超时/脚本异常一律先定位修复，禁止绕开成员" if fix_flag else ""
    return f"仅允许在成员 {rendered} 时不调度{suffix}"


def render_team_routing_block(team: dict[str, Any]) -> str:
    """Render the auto-generated TEAM_ROUTING markdown block from team.json data."""
    pm_id = str(team.get("pm") or "").strip()
    members = team.get("members") if isinstance(team.get("members"), dict) else {}
    policies = team.get("policies") if isinstance(team.get("policies"), dict) else {}
    review_candidates = (
        team.get("review_candidates")
        if isinstance(team.get("review_candidates"), list)
        else []
    )
    channel_routing = (
        team.get("channel_routing")
        if isinstance(team.get("channel_routing"), dict)
        else {}
    )

    pm_line = (
        f"- **默认 PM**：{_format_pm(pm_id, members)}"
        if pm_id
        else "- **实时 PM 判定**：无静态兜底；完全由当前主会话入口（`sessions claim` / `COWORK_ACTIVE_PM`）按 `pm_by_main_cli` 动态确定"
    )
    has_tiers = any(
        isinstance(info, dict) and info.get("tier") in ("core", "peripheral")
        for info in members.values()
    )
    lines = [
        START_MARKER,
        "> 本区块由 `python3 -B tools/sync_code_first_skill.py` 从 `config/team.json` 自动生成，请勿手工修改；运行时真源以 `manage.py guide --json` / `config/team.json` 为准。",
        "",
        pm_line,
        f"- **活跃成员**：{_format_active_members(members)}",
    ]
    if has_tiers:
        lines.append(f"- **Tier-1 核心成员**：{_format_active_members(members, tier='core')}")
        lines.append(f"- **Tier-2 外围可插拔成员**：{_format_active_members(members, tier='peripheral')}")
    lines.extend([
        f"- **当前暂停成员**：{_format_paused_members(members)}",
        f"- **低额度预警成员**：{_format_low_quota_members(members)}",
        f"- **主会话 PM 可直接接手（仍须跨家族复核）**：{_format_pm_direct_author(policies, members)}",
        f"- **不调度硬边界（`fix_on_error` / `gate check-skip`）**：{_format_skip_policy(policies)}",
        f"- **审阅候选（`review_candidates`）**：{_format_review_candidates(review_candidates, members)}",
    ])

    web_configs = _format_web_channel_configs(members)
    if web_configs:
        lines.append(f"- **网页渠道模型与思考深度**：{web_configs}")

    lines.extend([
        "",
        "| `task_kind` | 路由通道（`channel_routing`） |",
        "| --- | --- |",
    ])

    for task_kind, channels in channel_routing.items():
        if isinstance(channels, list) and channels:
            rendered_channels = ", ".join(f"`{ch}`" for ch in channels)
        else:
            rendered_channels = "无"
        lines.append(f"| `{task_kind}` | {rendered_channels} |")

    lines.append(END_MARKER)
    return "\n".join(lines)


def _locate_block(skill_text: str) -> tuple[int, int] | str:
    start_count = skill_text.count(START_MARKER)
    end_count = skill_text.count(END_MARKER)
    if start_count != 1 or end_count != 1:
        return (
            f"ERROR: Expected exactly 1 {START_MARKER} and 1 {END_MARKER}, "
            f"found start={start_count}, end={end_count}."
        )
    start_idx = skill_text.index(START_MARKER)
    end_idx = skill_text.index(END_MARKER)
    if start_idx >= end_idx:
        return "ERROR: TEAM_ROUTING start marker appears after end marker."
    return (start_idx, end_idx + len(END_MARKER))


def check_skill_sync(skill_text: str, team: dict[str, Any]) -> tuple[bool, str]:
    """Verify that SKILL.md's TEAM_ROUTING block matches config/team.json."""
    located = _locate_block(skill_text)
    if isinstance(located, str):
        return (False, located)

    start_idx, end_idx = located
    current_block = skill_text[start_idx:end_idx]
    expected_block = render_team_routing_block(team)
    if current_block == expected_block:
        return (True, "OK: TEAM_ROUTING block is in sync with config/team.json.")

    diff = "".join(
        difflib.unified_diff(
            current_block.splitlines(keepends=True),
            expected_block.splitlines(keepends=True),
            fromfile="SKILL.md (current)",
            tofile="config/team.json (expected)",
        )
    )
    return (False, diff)


def sync_skill_text(skill_text: str, team: dict[str, Any]) -> str:
    """Return skill_text with the TEAM_ROUTING block replaced by rendered output."""
    located = _locate_block(skill_text)
    if isinstance(located, str):
        raise ValueError(located)
    start_idx, end_idx = located
    expected_block = render_team_routing_block(team)
    return skill_text[:start_idx] + expected_block + skill_text[end_idx:]


def load_team_config(path: Path = DEFAULT_TEAM_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync or check TEAM_ROUTING block in code-first-ops SKILL.md against config/team.json."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only check; exit 0 if in sync, print diff and exit 1 if drifted.",
    )
    parser.add_argument(
        "--team",
        type=Path,
        default=DEFAULT_TEAM_PATH,
        help="Path to config/team.json",
    )
    parser.add_argument(
        "--skill",
        type=Path,
        default=DEFAULT_SKILL_PATH,
        help="Path to .agents/skills/code-first-ops/SKILL.md",
    )
    args = parser.parse_args(argv)

    team = load_team_config(args.team)
    skill_text = args.skill.read_text(encoding="utf-8")

    if args.check:
        ok, detail = check_skill_sync(skill_text, team)
        print(detail)
        return 0 if ok else 1

    updated_text = sync_skill_text(skill_text, team)
    if updated_text != skill_text:
        args.skill.write_text(updated_text, encoding="utf-8")
        print(f"UPDATED: {args.skill}")
    else:
        print(f"UNCHANGED: {args.skill} is already in sync.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
