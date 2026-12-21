"""Strictly typed, allowlisted runner for a writing project's Code-First CLI gates."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ALLOWED_ACTIONS = frozenset({
    "check",
    "score",
    "gate",
    "fact_prep",
    "fact_submit",
    "compile",
    "daily_status",
    "studio_status",
    "status",
    "books",
})

ALLOWED_PROFILES = frozenset({"auto", "apocalypse", "slice-of-life", "short", "general"})
MAX_CHAPTERS_PER_CALL = 50
_CHAPTER_RE = re.compile(r"^第0*(\d+)章")


def resolve_studio_root(studio_root: str | Path | None = None) -> Path:
    if studio_root is None:
        studio_root = os.getenv("COWORK_NOVEL_STUDIO_ROOT")
    if not studio_root:
        raise ValueError("请指定 studio_root 或设置 COWORK_NOVEL_STUDIO_ROOT")
    root = Path(studio_root).expanduser().resolve()
    if not (root / "manage.py").is_file():
        raise ValueError(f"创作项目目录缺少 manage.py: {root}")
    return root


def _ensure_within(root: Path, candidate: Path, label: str) -> Path:
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} 越界，必须位于 {root} 目录内: {candidate}") from exc
    return resolved


def resolve_book_root(studio_root: Path, book: str | None = None) -> Path:
    if book is None:
        active_file = studio_root / ".active-book"
        if not active_file.is_file():
            raise ValueError(f"缺少 .active-book 且未显式指定 book: {active_file}")
        raw_book = active_file.read_text(encoding="utf-8").strip()
    else:
        if not isinstance(book, str) or not book.strip():
            raise ValueError("book 必须为非空相对路径")
        raw_book = book.strip()
    if not raw_book or raw_book.startswith(("/", "~")) or ".." in Path(raw_book).parts:
        raise ValueError(f"非法 book 路径: {raw_book!r}")
    book_root = _ensure_within(studio_root, studio_root / raw_book, "book")
    if not book_root.is_dir():
        raise ValueError(f"书目目录不存在: {book_root}")
    return book_root


def _validate_chapters(chapters: list[int] | None) -> list[int]:
    if not isinstance(chapters, list) or not chapters:
        raise ValueError("chapters 必须为非空正整数列表")
    if len(chapters) > MAX_CHAPTERS_PER_CALL:
        raise ValueError(f"单次最多检查 {MAX_CHAPTERS_PER_CALL} 章，当前 {len(chapters)} 章")
    result: list[int] = []
    seen: set[int] = set()
    for ch in chapters:
        if type(ch) is not int or ch < 1 or ch > 99999:
            raise ValueError(f"非法章号: {ch!r}（必须为 1–99999 的整数）")
        if ch not in seen:
            seen.add(ch)
            result.append(ch)
    return result


def find_chapter_file(book_root: Path, chapter: int) -> Path:
    if type(chapter) is not int or chapter < 1 or chapter > 99999:
        raise ValueError(f"非法章号: {chapter!r}")
    prose_dir = book_root / "正文"
    if not prose_dir.is_dir():
        raise ValueError(f"正文目录不存在: {prose_dir}")
    matches: list[Path] = []
    for path in sorted(prose_dir.rglob("*.md")):
        rel_parts = path.relative_to(prose_dir).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        m = _CHAPTER_RE.match(path.name)
        if m and int(m.group(1)) == chapter:
            matches.append(path)
    if not matches:
        raise ValueError(f"未找到第 {chapter} 章正文文件（目录: {prose_dir}）")
    if len(matches) > 1:
        names = ", ".join(str(p.relative_to(book_root)) for p in matches)
        raise ValueError(f"第 {chapter} 章匹配到多个正文文件: {names}")
    return matches[0]


def _run_manage(studio_root: Path, args: list[str], timeout_sec: int) -> dict[str, Any]:
    cmd = [sys.executable, "-B", str(studio_root / "manage.py"), *args]
    try:
        res = subprocess.run(
            cmd,
            cwd=str(studio_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": -1, "error": f"manage.py 执行超时（>{timeout_sec}s）"}
    except OSError as exc:
        return {"ok": False, "exit_code": -1, "error": f"启动 manage.py 失败: {exc}"}

    stdout = (res.stdout or "").strip()
    stderr = (res.stderr or "").strip()
    payload: Any = None
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None

    ok = res.returncode == 0
    if isinstance(payload, dict) and "ok" in payload:
        ok = ok and bool(payload["ok"])

    out: dict[str, Any] = {
        "ok": ok,
        "exit_code": res.returncode,
    }
    if payload is not None:
        out["payload"] = payload
    elif stdout:
        out["stdout"] = stdout
    if stderr:
        out["stderr"] = stderr
    return out


def run_novel_gate(
    action: str,
    *,
    chapters: list[int] | None = None,
    book: str | None = None,
    receipt_path: str | None = None,
    profile: str = "auto",
    guardrails: bool = True,
    timeout_sec: int = 120,
    studio_root: str | Path | None = None,
) -> dict[str, Any]:
    """Execute an allowlisted writing-project gate with structured arguments."""
    try:
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"不支持的 action: {action!r}，允许值: {sorted(ALLOWED_ACTIONS)}")
        if profile not in ALLOWED_PROFILES:
            raise ValueError(f"不支持的 profile: {profile!r}，允许值: {sorted(ALLOWED_PROFILES)}")
        if type(guardrails) is not bool:
            raise ValueError("guardrails 必须为布尔值")
        if type(timeout_sec) is not int or timeout_sec < 1 or timeout_sec > 600:
            raise ValueError("timeout_sec 必须为 1–600 的整数")

        root = resolve_studio_root(studio_root)

        if action in ("status", "books"):
            res = _run_manage(root, [action, "--json"], timeout_sec)
            return {"ok": res["ok"], "action": action, "studio_root": str(root), "result": res}

        book_root = resolve_book_root(root, book=book)

        if action in ("compile", "daily_status", "studio_status"):
            cli_cmd = action.replace("_", "-")
            res = _run_manage(root, [cli_cmd, "--project-root", str(book_root), "--json"], timeout_sec)
            return {
                "ok": res["ok"],
                "action": action,
                "book": str(book_root.relative_to(root)),
                "result": res,
            }

        if action == "fact_submit":
            if not isinstance(receipt_path, str) or not receipt_path.strip():
                raise ValueError("fact_submit 必须提供 receipt_path")
            raw_receipt = Path(receipt_path.strip()).expanduser()
            candidate = raw_receipt if raw_receipt.is_absolute() else (book_root / raw_receipt)
            resolved_receipt = _ensure_within(root, candidate, "receipt_path")
            if not resolved_receipt.is_file() or resolved_receipt.suffix.lower() != ".json":
                raise ValueError(f"receipt_path 必须是存在的 .json 文件: {resolved_receipt}")
            res = _run_manage(
                root,
                ["fact-submit", "--project-root", str(book_root), str(resolved_receipt), "--json"],
                timeout_sec,
            )
            return {
                "ok": res["ok"],
                "action": action,
                "book": str(book_root.relative_to(root)),
                "receipt_path": str(resolved_receipt),
                "result": res,
            }

        chapter_nums = _validate_chapters(chapters)
        chapter_results: list[dict[str, Any]] = []
        all_ok = True

        for ch in chapter_nums:
            entry: dict[str, Any] = {"chapter": ch}
            if action in ("check", "gate"):
                ch_file = find_chapter_file(book_root, ch)
                entry["chapter_file"] = str(ch_file.relative_to(book_root))
                args = ["check-chapter", str(ch_file), "--profile", profile, "--json"]
                if guardrails:
                    args.insert(-1, "--guardrails")
                check_res = _run_manage(root, args, timeout_sec)
                entry["check"] = check_res
                all_ok = all_ok and check_res["ok"]
            if action in ("score", "gate"):
                score_res = _run_manage(
                    root,
                    ["score-100", "--project-root", str(book_root), "--chapter", str(ch), "--json"],
                    timeout_sec,
                )
                entry["score"] = score_res
                all_ok = all_ok and score_res["ok"]
            if action == "fact_prep":
                prep_res = _run_manage(
                    root,
                    ["fact-prep", "--project-root", str(book_root), "--chapter", str(ch), "--json"],
                    timeout_sec,
                )
                entry["fact_prep"] = prep_res
                all_ok = all_ok and prep_res["ok"]
            chapter_results.append(entry)

        return {
            "ok": all_ok,
            "action": action,
            "book": str(book_root.relative_to(root)),
            "chapters": chapter_results,
        }
    except (ValueError, OSError, UnicodeError) as exc:
        return {"ok": False, "action": action, "error": str(exc)}
