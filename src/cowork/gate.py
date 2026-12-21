"""Unified role, Web-first dispatch, cross-family review, and delivery gates."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from .config import load_team, resolve_active_pm, resolve_main_cli, resolve_member_id
from .taxonomy import TaskGroup, TaskKind, known_kinds
from . import budget

logger = logging.getLogger("cowork.gate")

_KIND_GROUPS = {
    "CODE_KINDS": TaskGroup.CODE,
    "TEXT_KINDS": TaskGroup.TEXT,
    "WEB_FIRST_KINDS": TaskGroup.WEB_FIRST,
}


def get_kinds(group: str | None = None):
    if group is not None:
        return known_kinds(group)
    return sorted(known_kinds())


def __getattr__(name: str):
    if name == "KINDS":
        return get_kinds()
    if name in _KIND_GROUPS:
        return get_kinds(_KIND_GROUPS[name])
    raise AttributeError(name)


WEB_CHANNELS = frozenset({"gemini_web", "google_flow", "chatgpt_web"})
VISUAL_CHANNELS = frozenset({"google_flow", "chatgpt_web"})
ALL_DISPATCH_CHANNELS = sorted(WEB_CHANNELS | {"local_cli", "local_qwen_image"})
PLATFORMS = ("generic",)
FALLBACK_REASONS = ("quota_exhausted", "web_unavailable", "auth_or_captcha")


def evidence(path: str | Path | None) -> bool:
    if not path:
        return False
    try:
        p = Path(path)
        return p.exists() and p.is_file() and not p.is_symlink() and p.stat().st_size > 0
    except OSError:
        return False


def json_evidence(path: str | Path | None) -> dict[str, Any] | None:
    if not evidence(path):
        return None
    try:
        with Path(path).open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, ValueError):
        return None


def nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def pool_evidence(path: str | Path | None, pool: str) -> bool:
    data = json_evidence(path)
    return (
        data is not None
        and data.get("pool") == pool
        and data.get("status") in ("exhausted", "unavailable")
        and nonempty(data.get("checked_at"))
        and nonempty(data.get("evidence"))
        and evidence(data.get("evidence"))
    )


def web_receipt(
    path: str | Path | None,
    author_family: str,
    *,
    task_kind: str | None = None,
    expected_task_id: str | None = None,
    expected_frozen_file: str | Path | None = None,
) -> bool:
    return _valid_receipt(json_evidence(path), author_family, task_kind, expected_task_id, expected_frozen_file)


def _valid_receipt(data, author_family, task_kind, expected_task_id, expected_frozen_file) -> bool:
    allowed = VISUAL_CHANNELS if task_kind == TaskKind.VIDEO.value else VISUAL_CHANNELS | {"local_qwen_image"}
    if task_kind in get_kinds(TaskGroup.TEXT.value):
        allowed = {"gemini_web"}
    if data is None:
        return False
    if not (
        nonempty(data.get("task_id"))
        and nonempty(data.get("frozen_file"))
        and nonempty(data.get("evidence_file"))
        and isinstance(data.get("frozen_sha256"), str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", data["frozen_sha256"]) is not None
        and data.get("channel") in allowed
        and nonempty(data.get("author_family"))
        and data["author_family"].strip().lower() == author_family
    ):
        return False
    frozen_path = Path(data["frozen_file"])
    if not evidence(frozen_path) or not evidence(data["evidence_file"]):
        return False
    try:
        actual_sha = hashlib.sha256(frozen_path.read_bytes()).hexdigest().lower()
    except OSError:
        return False
    if actual_sha != data["frozen_sha256"].lower():
        return False
    if expected_task_id is not None:
        if not nonempty(expected_task_id) or data["task_id"].strip() != expected_task_id.strip():
            return False
    if expected_frozen_file is not None:
        if not evidence(expected_frozen_file):
            return False
        try:
            if not frozen_path.samefile(Path(expected_frozen_file)):
                return False
        except OSError:
            return False
    return True


def check_role(
    author: str,
    reviewer: str,
    pm: str | None = None,
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    team: dict[str, Any] | None = None,
    *,
    main_cli: str | None = None,
    main_session_id: str | None = None,
) -> dict[str, Any]:
    team = load_team() if team is None else team
    entry = resolve_main_cli(main_cli, main_session_id)
    return _check_role(author, reviewer, pm, fallback_reason, fallback_evidence, team, entry)


def _check_role(author, reviewer, pm, fallback_reason, fallback_evidence, team, entry):
    members = team["members"]
    active_pm = resolve_active_pm(team, main_cli=entry)
    if pm is not None and pm != active_pm:
        raise ValueError("pm does not match active PM")
    try:
        author = resolve_member_id(author, team)
        reviewer = resolve_member_id(reviewer, team)
    except ValueError as exc:
        raise ValueError("author, reviewer and PM must be known members") from exc
    if fallback_reason == "auth_or_captcha":
        raise ValueError("authentication or captcha prohibits fallback or pool switching")
    if active_pm not in members:
        raise ValueError("author, reviewer and PM must be known members")
    direct = team["policies"].get("pm_direct_author_by_main_cli", {}).get(entry)
    if author == active_pm and direct != active_pm and (
        not nonempty(fallback_reason) or not evidence(fallback_evidence)
    ):
        raise ValueError("PM author requires a nonempty fallback reason and evidence file")
    if author == reviewer:
        raise ValueError("author and reviewer must differ")
    for ident in (author, reviewer):
        if members[ident].get("paused") is True:
            reason = members[ident].get("paused_reason", "")
            suffix = f": {reason}" if reason else ""
            raise ValueError(f"member {ident} is paused{suffix}")
    if members[author]["family"] == members[reviewer]["family"]:
        raise ValueError("same-family review forbidden")
    allowed = members[author].get("reviewer_families")
    if allowed is not None and members[reviewer]["family"] not in allowed:
        raise ValueError(f"reviewer family not allowed for {author}")
    return {"ok": True, "author": author, "reviewer": reviewer, "pm": active_pm}


def check_dispatch(
    *,
    task_kind: str,
    channel: str,
    platform: str = "generic",
    fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    google_flow_evidence: str | Path | None = None,
    context_file: str | Path | None = None,
    require_context_if_exists: str | Path | None = None,
) -> dict[str, Any]:
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported platform: {platform}")
    if task_kind not in get_kinds():
        raise ValueError(f"unknown task kind: {task_kind}")
    if channel not in ALL_DISPATCH_CHANNELS:
        raise ValueError(f"unknown channel: {channel}")
    if fallback_reason is not None and fallback_reason not in FALLBACK_REASONS:
        raise ValueError(f"unknown fallback reason: {fallback_reason}")

    for value in (require_context_if_exists, context_file):
        if value is not None and not str(value).strip():
            raise ValueError("context path must be nonempty")

    expected = Path(require_context_if_exists) if require_context_if_exists is not None else None
    if expected is not None and expected.exists():
        if not evidence(context_file) or not Path(context_file).samefile(expected):
            raise ValueError("existing expected context requires the matching nonempty context file")
    elif context_file is not None and not evidence(context_file):
        raise ValueError("context file must be a nonempty regular non-symlink file")

    if fallback_reason == "auth_or_captcha":
        raise ValueError("authentication or captcha prohibits fallback or pool switching")

    if task_kind in get_kinds(TaskGroup.TEXT.value):
        if channel not in {"gemini_web", "local_cli"}:
            raise ValueError("text tasks require gemini_web or local_cli")
        return {"ok": True}
    if task_kind in get_kinds(TaskGroup.CODE.value):
        if channel != "local_cli":
            raise ValueError("unsupported code channel")
        return {"ok": True}
    if channel in VISUAL_CHANNELS:
        return {"ok": True}
    if task_kind == TaskKind.VIDEO.value:
        raise ValueError("video does not permit fallback")
    if task_kind == TaskKind.IMAGE.value and channel != "local_qwen_image":
        raise ValueError("image fallback requires local_qwen_image")
    if fallback_reason not in ("quota_exhausted", "web_unavailable"):
        raise ValueError("fallback reason required")
    if not pool_evidence(google_flow_evidence, "google_flow") or not pool_evidence(
        chatgpt_web_evidence, "chatgpt_web"
    ):
        raise ValueError("valid Google Flow and ChatGPT Web JSON evidence required before Qwen")
    return {"ok": True}


def check_review(
    *,
    task_kind: str,
    author_family: str,
    reviewer_family: str,
    platform: str = "generic",
    web_receipt_path: str | Path | None = None,
    expected_task_id: str | None = None,
    expected_frozen_file: str | Path | None = None,
    fallback_reason: str | None = None,
    google_flow_evidence: str | Path | None = None,
    chatgpt_web_evidence: str | Path | None = None,
) -> dict[str, Any]:
    if fallback_reason == "auth_or_captcha":
        raise ValueError("authentication or captcha prohibits fallback or pool switching")
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported platform: {platform}")
    if task_kind not in get_kinds():
        raise ValueError(f"unknown task kind: {task_kind}")
    author = author_family.strip().lower()
    reviewer = reviewer_family.strip().lower()
    if not author or not reviewer:
        raise ValueError("author and reviewer families must be nonempty")
    if author == reviewer:
        raise ValueError("same-family review forbidden")
    if task_kind in get_kinds(TaskGroup.WEB_FIRST.value):
        receipt = json_evidence(web_receipt_path)
        if not _valid_receipt(receipt, author, task_kind, expected_task_id, expected_frozen_file):
            raise ValueError("Web-first review requires a valid Web JSON receipt matching the author")
        if task_kind == TaskKind.IMAGE.value and receipt["channel"] == "local_qwen_image":
            if not pool_evidence(google_flow_evidence, "google_flow") or not pool_evidence(
                chatgpt_web_evidence, "chatgpt_web"
            ):
                raise ValueError("valid Google Flow and ChatGPT Web JSON evidence required before Qwen")
    return {"ok": True}


def _check_delivery_impl(
    task_dir: str | Path,
    author: str,
    reviewer: str,
    author_log: str | Path,
    review_file: str | Path,
    task_kind: str,
    web_receipt: str | Path | None = None,
    pm: str | None = None,
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    platform: str = "generic",
    team: dict[str, Any] | None = None,
    *,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    verify_evidence: str | Path | None = None,
    require_matching_fingerprint: bool = False,
    google_flow_evidence: str | Path | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
) -> dict[str, Any]:
    team = load_team() if team is None else team
    if not nonempty(task_kind) or task_kind not in get_kinds():
        raise ValueError("unknown task kind")
    result = check_role(author, reviewer, pm, fallback_reason, fallback_evidence, team,
                        main_cli=main_cli, main_session_id=main_session_id)
    author, reviewer = result["author"], result["reviewer"]
    files = (
        ("brief", Path(task_dir) / "brief.md"),
        ("thread", Path(task_dir) / "thread.md"),
        ("author log", Path(author_log)),
        ("review file", Path(review_file)),
    )
    for label, path in files:
        if not evidence(path):
            raise ValueError(label + " must be a nonempty regular non-symlink file")
    for idx, (label, path) in enumerate(files):
        for other_label, other_path in files[idx + 1 :]:
            if path.samefile(other_path):
                raise ValueError(label + " and " + other_label + " must be different files")
    with Path(review_file).open("rb") as review:
        error_prefix = b"[ERROR]"
        if review.readline(len(error_prefix)) == error_prefix:
            raise ValueError("review file appears to be an error log, not a review")
    if task_kind in get_kinds(TaskGroup.CODE.value) and author == "gemini_web":
        raise ValueError("gemini_web cannot author code tasks")
    if task_kind in get_kinds(TaskGroup.WEB_FIRST.value):
        if author == "gemini_web":
            raise ValueError("gemini_web cannot author image or video tasks")
        check_review(
            task_kind=task_kind,
            platform=platform,
            author_family=team["members"][author]["family"],
            reviewer_family=team["members"][reviewer]["family"],
            web_receipt_path=web_receipt,
            expected_task_id=Path(task_dir).resolve().name or None,
            expected_frozen_file=author_log,
            fallback_reason=fallback_reason,
            google_flow_evidence=google_flow_evidence,
            chatgpt_web_evidence=chatgpt_web_evidence,
        )
    if require_matching_fingerprint and verify_evidence is None:
        raise ValueError("verification evidence with workspace fingerprint is required")
    if verify_evidence is not None:
        try:
            data = json_evidence(verify_evidence)
        except RecursionError:
            data = None
        if data is None:
            raise ValueError("verification evidence must be a nonempty regular non-symlink JSON object file")
        if require_matching_fingerprint:
            from .cli import workspace_fingerprint
            recorded = data.get("workspace_fingerprint")
            current = workspace_fingerprint()
            if (not isinstance(recorded, dict) or not isinstance(current, dict)
                or not isinstance(recorded.get("git_head"), str)
                or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", recorded["git_head"]) is None
                or not isinstance(recorded.get("dirty_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", recorded["dirty_sha256"]) is None
                or type(recorded.get("dirty_files")) is not int or recorded["dirty_files"] < 0
                or type(current.get("dirty_files")) is not int or current["dirty_files"] < 0
                or any(recorded[k] != current[k] for k in ("git_head", "dirty_sha256", "dirty_files"))):
                raise ValueError("verification evidence workspace fingerprint is missing, invalid or mismatched")
        tests = data.get("tests")
        top_rc = data.get("returncode")
        tests_rc = tests.get("returncode") if isinstance(tests, dict) else None
        is_zero_rc = lambda rc: isinstance(rc, int) and not isinstance(rc, bool) and rc == 0
        if not (data.get("ok") is True or is_zero_rc(top_rc) or is_zero_rc(tests_rc)):
            raise ValueError("verification evidence must report ok=true or returncode=0 (top-level or in tests)")
    return result


def _record_acceptance(args, kwargs, outcome: str, reason: str | None) -> None:
    author = kwargs.get("author")
    if author is None and len(args) > 1:
        author = args[1]
    task_kind = kwargs.get("task_kind")
    if task_kind is None and len(args) > 5:
        task_kind = args[5]
    if not isinstance(author, str) or not isinstance(task_kind, str):
        return
    if task_kind not in get_kinds():
        return
    try:
        task_dir = kwargs.get("task_dir") or (args[0] if args else None)
        task_id = kwargs.get("task_id")
        if task_id is None and task_dir and kwargs.get("attempt_id") is None:
            task_id = Path(task_dir).resolve().name
        budget.record_acceptance(
            member=author,
            task_kind=task_kind,
            outcome=outcome,
            team=kwargs.get("team"),
            reviewer=kwargs.get("reviewer") or (args[2] if len(args) > 2 else None),
            reason=reason,
            source="gate.check_delivery",
            task_id=task_id,
            attempt_id=kwargs.get("attempt_id"),
            require_match=kwargs.get("attempt_id") is not None,
        )
    except Exception as exc:
        if outcome == "passed" and kwargs.get("attempt_id") is not None:
            raise
        logger.warning("acceptance record failed author=%s task_kind=%s err=%s", author, task_kind, exc)


def check_delivery(*args, **kwargs):
    try:
        result = _check_delivery_impl(*args, **kwargs)
    except Exception as exc:
        _record_acceptance(args, kwargs, "failed", str(exc))
        raise
    _record_acceptance(args, kwargs, "passed", None)
    return result
