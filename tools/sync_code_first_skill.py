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


def _format_active_members(members: dict[str, Any]) -> str:
    items: list[str] = []
    for member_id, info in members.items():
        if not isinstance(info, dict) or info.get("paused") is True:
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


def _format_review_candidates(candidates: list[Any], members: dict[str, Any]) -> str:
    items: list[str] = []
    for candidate in candidates:
        member_id = str(candidate)
        info = members.get(member_id)
        if isinstance(info, dict) and info.get("paused") is True:
            items.append(f"`{member_id}`（暂停）")
        else:
            items.append(f"`{member_id}`")
    return "、".join(items) if items else "无"


def render_team_routing_block(team: dict[str, Any]) -> str:
    """Render the auto-generated TEAM_ROUTING markdown block from team.json data."""
    pm_id = str(team.get("pm") or "").strip()
    members = team.get("members") if isinstance(team.get("members"), dict) else {}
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

    lines = [
        START_MARKER,
        "> 本区块由 `python3 -B tools/sync_code_first_skill.py` 从 `config/team.json` 自动生成，请勿手工修改；运行时真源以 `manage.py guide --json` / `config/team.json` 为准。",
        "",
        f"- **默认 PM**：{_format_pm(pm_id, members)}",
        f"- **活跃成员**：{_format_active_members(members)}",
        f"- **当前暂停成员**：{_format_paused_members(members)}",
        f"- **审阅候选（`review_candidates`）**：{_format_review_candidates(review_candidates, members)}",
        "",
        "| `task_kind` | 路由通道（`channel_routing`） |",
        "| --- | --- |",
    ]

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
