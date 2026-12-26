"""Unified Code-First CLI for The Co-Work Compendium."""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from . import budget, dispatch, gate, monitor, quota, router, sessions, terminal as terminal_io
from .pill import manager as pill_manager
from .config import (
    DEEPSEEK_PATCH_DIR,
    ROOT,
    STATE_DIR,
    TEAM_FILE,
    load_guide,
    load_team,
    resolve_active_pm,
    resolve_main_cli,
    resolve_member_id,
)
from .taxonomy import taxonomy_payload


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


_SYNTAX_CACHE: dict[tuple[str, int, int, int, int], str | None] = {}


_FINGERPRINT_UNTRACKED_PREFIXES = (b"src/", b"tests/", b"config/", b"tools/")
_FINGERPRINT_UNTRACKED_FILES = frozenset({b"manage.py"})


def workspace_fingerprint(root: Path = ROOT) -> dict[str, Any] | None:
    """Hash tracked worktree changes and untracked core source/config/test files without updating the git index."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    try:
        def git(*args: str) -> bytes:
            return subprocess.check_output(["git", "-C", str(root), *args], env=env, stderr=subprocess.DEVNULL)
        output = git("status", "--porcelain=v2", "--branch", "--untracked-files=all", "-z")
        records = output.split(b"\0")
        head = "(initial)"
        paths: set[bytes] = set()
        i = 0
        while i < len(records):
            record = records[i]
            if not record:
                i += 1
                continue
            if record.startswith(b"# branch.oid "):
                head = record[len(b"# branch.oid "):].decode("ascii")
            elif record.startswith(b"1 "):
                # Ordinary records have eight fixed fields followed by the path.
                fields = record.split(b" ", 8)
                if len(fields) != 9:
                    raise ValueError("invalid porcelain v2 ordinary record")
                paths.add(fields[8])
            elif record.startswith(b"2 "):
                # Rename records have nine fixed fields followed by the new path;
                # the original path is the next NUL-separated field.
                fields = record.split(b" ", 9)
                if len(fields) != 10:
                    raise ValueError("invalid porcelain v2 rename record")
                paths.add(fields[9])
                i += 1
                if i >= len(records) or not records[i]:
                    raise ValueError("missing porcelain v2 original rename path")
                paths.add(records[i])
            elif record.startswith(b"u "):
                fields = record.split(b" ", 10)
                if len(fields) != 11:
                    raise ValueError("invalid porcelain v2 unmerged record")
                paths.add(fields[10])
            elif record.startswith(b"? "):
                untracked = record[2:]
                if untracked in _FINGERPRINT_UNTRACKED_FILES or untracked.startswith(_FINGERPRINT_UNTRACKED_PREFIXES):
                    paths.add(untracked)
            i += 1
        if head == "(initial)":
            try:
                head = git("rev-parse", "HEAD").strip().decode("ascii")
            except subprocess.CalledProcessError:
                pass
        digest = hashlib.sha256()
        for raw in sorted(paths):
            path = root / os.fsdecode(raw)
            if path.is_symlink():
                content = b"L" + os.fsencode(os.readlink(path))
            elif path.is_file():
                content = b"F" + path.read_bytes()
            elif path.is_dir():
                content = b"D"
            else:
                content = b"X"
            digest.update(len(raw).to_bytes(8, "big") + raw + len(content).to_bytes(8, "big") + content)
        return {"git_head": head, "dirty_sha256": digest.hexdigest(), "dirty_files": len(paths)}
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None


def _format_low_quota_note(info: dict[str, Any]) -> str:
    reason = str(info.get("reason") or "").strip()
    reset_at = info.get("reset_at")
    if isinstance(reset_at, str) and reset_at.strip():
        if reason and reset_at not in reason:
            return f"{reason}（预计刷新：{reset_at}）"
        return reason or f"预计刷新：{reset_at}"
    return reason


def status(main_cli: str | None = None, main_session_id: str | None = None) -> dict[str, Any]:
    team = load_team()
    databases: dict[str, Any] = {}
    for name in team.get("databases", ()):
        path = STATE_DIR / name
        exists = path.is_file() and not path.is_symlink()
        databases[name] = {"exists": exists, "size_bytes": path.stat().st_size if exists else None}
    paused_members = {
        ident: cfg.get("paused_reason", "")
        for ident, cfg in team["members"].items()
        if cfg.get("paused") is True
    }
    hidden_members = [
        ident for ident, cfg in team["members"].items()
        if cfg.get("hidden") is True
    ]
    quota_snap = quota.list_cooldowns(prune=False)
    active_cooldowns = quota_snap.get("active") if isinstance(quota_snap.get("active"), dict) else {}
    dynamic_low = quota_snap.get("low_quota") if isinstance(quota_snap.get("low_quota"), dict) else {}
    member_modes = quota_snap.get("member_modes") if isinstance(quota_snap.get("member_modes"), dict) else {}
    low_map = quota.effective_low_quota(team, dynamic_low=dynamic_low)
    low_quota_members = {ident: _format_low_quota_note(info) for ident, info in low_map.items()}
    members_availability = quota.member_availability(
        team, cooldowns=active_cooldowns, dynamic_low=dynamic_low,
    )
    for ident, mode_info in member_modes.items():
        if ident in members_availability and isinstance(mode_info, dict):
            members_availability[ident]["active_mode"] = {
                "mode": mode_info.get("mode"),
                "reset_at": mode_info.get("reset_at"),
                "fallback_mode": mode_info.get("fallback_mode", "cost_effective"),
            }
    routing_live = quota.live_routing(team, availability=members_availability)
    review_live = quota.live_review_candidates(team, availability=members_availability)
    entry = resolve_main_cli(main_cli, main_session_id)
    active_pm = resolve_active_pm(team, main_cli=entry, required=False)
    pm_direct_author_enabled = (
        bool(active_pm)
        and team.get("policies", {}).get("pm_direct_author_by_main_cli", {}).get(entry) == active_pm
    )
    avoid_window_members = {
        ident: info["avoid_window"]
        for ident, info in members_availability.items()
        if isinstance(info.get("avoid_window"), dict)
    }
    return {
        "ok": True,
        "schema_version": team.get("schema_version", 2),
        "config": str(TEAM_FILE),
        "member_count": len(team["members"]),
        "pm": active_pm,
        "pm_direct_author_enabled": pm_direct_author_enabled,
        "fix_on_error": bool(team.get("policies", {}).get("fix_on_error", True)),
        "skip_member_only_when": list(team.get("policies", {}).get("skip_member_only_when") or ["paused", "cooldown"]),
        "paused_members": paused_members,
        "hidden_members": hidden_members,
        "visible_member_count": len(team["members"]) - len(hidden_members),
        "low_quota_members": low_quota_members,
        "avoid_window_members": avoid_window_members,
        "members": members_availability,
        "live_routing": routing_live,
        "live_review_candidates": review_live,
        "databases": databases,
        "locks": {},
        "quota_cooldowns": active_cooldowns,
        "member_modes": member_modes,
    }


def syntax_audit() -> dict[str, Any]:
    checked = 0
    errors: list[dict[str, str]] = []
    targets = (
        [ROOT / "manage.py"]
        + sorted((ROOT / "src" / "cowork").glob("*.py"))
        + sorted((ROOT / "tools").glob("*.py"))
        + sorted((ROOT / "tests").glob("*.py"))
    )
    for path in targets:
        if path.is_symlink() or not path.is_file():
            continue
        checked += 1
        try:
            resolved = path.resolve()
            stat = resolved.stat()
            key = (str(resolved), stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            if key not in _SYNTAX_CACHE:
                try:
                    ast.parse(resolved.read_text(encoding="utf-8"), filename=str(path))
                except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                    _SYNTAX_CACHE[key] = str(exc)
                else:
                    _SYNTAX_CACHE[key] = None
            error = _SYNTAX_CACHE[key]
            if error is not None:
                errors.append({"file": str(path), "error": error})
        except (SyntaxError, UnicodeDecodeError, OSError, RuntimeError) as exc:
            errors.append({"file": str(path), "error": str(exc)})
    return {"ok": not errors, "checked": checked, "errors": errors}


def _discover_test_targets() -> list[str]:
    targets: list[str] = []
    for folder in (ROOT / "tests", ROOT / "tools"):
        if folder.is_dir():
            for path in sorted(folder.glob("test_*.py")):
                targets.append(str(path))
    return targets


def check() -> dict[str, Any]:
    started = time.perf_counter()
    result = status()
    syntax = syntax_audit()
    result["syntax"] = syntax
    test_files = _discover_test_targets()
    test_dirs = [ROOT / "tests", ROOT / "tools"]
    original_path = list(sys.path)
    original_cwd = Path.cwd()
    original_dont_write_bytecode = sys.dont_write_bytecode
    output = io.StringIO()
    stderr = io.StringIO()
    test_result = None
    test_error = None
    for folder in reversed([ROOT, ROOT / "src", *test_dirs]):
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
    sys.dont_write_bytecode = True
    prev_suite_flag = quota._TEST_SUITE_ACTIVE
    quota._TEST_SUITE_ACTIVE = True
    try:
        os.chdir(ROOT)
        loader = unittest.TestLoader()
        suite = unittest.TestSuite()
        for folder in test_dirs:
            if folder.is_dir():
                suite.addTests(loader.discover(str(folder), pattern="test_*.py", top_level_dir=str(folder)))
        with contextlib.redirect_stdout(output):
            test_result = unittest.TextTestRunner(stream=stderr, verbosity=2).run(suite)
        if test_result.testsRun == 0:
            test_error = "unittest discovery ran 0 tests"
    except Exception as exc:
        test_error = f"unittest discovery/runner failed: {type(exc).__name__}: {exc}"
    finally:
        quota._TEST_SUITE_ACTIVE = prev_suite_flag
        os.chdir(original_cwd)
        sys.dont_write_bytecode = original_dont_write_bytecode
        sys.path[:] = original_path
    test_returncode = 0 if test_result is not None and test_result.wasSuccessful() and test_error is None else 1
    if test_error:
        stderr.write(test_error + "\n")
    skipped = len(test_result.skipped) if test_result is not None else 0
    if skipped:
        test_returncode = 1
        stderr.write("skipped tests are forbidden in check\n")
    result["tests"] = {
        "runner": "unittest",
        "files": len(test_files),
        "returncode": test_returncode,
        "skipped": skipped,
        "output": output.getvalue(),
        "stderr": stderr.getvalue(),
    }
    result["ok"] = (
        syntax["ok"]
        and test_returncode == 0
        and all(item["exists"] for item in result["databases"].values())
    )
    result["workspace_fingerprint"] = workspace_fingerprint()
    result["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def _http_mcp_health() -> dict[str, Any]:
    offline = {"running": False, "pid": None, "ok": True, "stale": False}
    try:
        pid_file = Path(os.getenv("COWORK_MCP_PID_FILE") or STATE_DIR / "cowork_http_mcp.pid")
        raw = pid_file.read_text(encoding="ascii").strip()
        if not raw.isdecimal() or (pid := int(raw)) <= 0:
            return offline
    except (OSError, ValueError):
        return offline
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return {**offline, "pid": pid}
    except PermissionError:
        pass

    result = {"running": True, "pid": pid, "ok": False, "stale": False}
    try:
        from .mcp_server import probe_http_mcp
        host = os.getenv("COWORK_MCP_HOST") or "127.0.0.1"
        port = os.getenv("COWORK_MCP_PORT") or "8765"
        path = os.getenv("COWORK_MCP_PATH") or "/mcp"
        probe = probe_http_mcp(f"http://{host}:{port}/{path.lstrip('/')}", expected_pid=pid)
        stale = bool(probe.get("stale") or (probe.get("runtime") or {}).get("stale"))
        result.update(stale=stale, ok=probe.get("ok") is True and not stale,
                      errors=probe.get("errors", []))
    except Exception as exc:
        result["errors"] = [f"{type(exc).__name__}: {exc}"]
    return result


def _http_mcp_e2e(mcp_http: dict[str, Any]) -> dict[str, Any]:
    if not mcp_http.get("running"):
        return {
            "ok": False,
            "error": "HTTP MCP server is not running; start it with tools/restart_cowork_http_mcp.sh",
        }
    try:
        from .mcp_server import probe_http_mcp_e2e
        host = os.getenv("COWORK_MCP_HOST") or "127.0.0.1"
        port = os.getenv("COWORK_MCP_PORT") or "8765"
        path = os.getenv("COWORK_MCP_PATH") or "/mcp"
        url = f"http://{host}:{port}/{path.lstrip('/')}"
        return probe_http_mcp_e2e(url, expected_pid=mcp_http.get("pid"))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


_AUTO_HIDDEN_PREFIX = "未检测到本机 CLI"
_NOT_IN_TEAM_REASON = "未加入团队（已从视图隐藏）"
_PM_FALLBACK_ORDER = (
    "antigravity", "claude", "codex", "gemini_pi", "deepseek",
    "doubao", "codebuddy", "aws_quick", "grok",
)
_CLI_RECOMMEND_NOTES: dict[str, str] = {
    "antigravity": "全局调度、规划与全栈实现",
    "agy_worker": "AGY 独立执行位（Flash-Lite/Flash/Pro/Ultra 四档精准路由）",
    "claude": "复杂架构设计与深度代码审查",
    "codex": "代码实现、调试与跨家族只读复核",
    "deepseek": "高性价比推理、代码实现与只读复核",
    "gemini_pi": "长文档写作、调研与开发",
    "aws_quick": "跨家族只读复核与方案规划",
    "doubao": "跨家族只读复核与轻量代码实现",
    "codebuddy": "轻量开发与多家族复核",
    "grok": "跨家族复核与快查分析",
}


def _member_cli_installed(ident: str, entry: dict[str, Any], probe: dict[str, Any]) -> tuple[bool, str | None]:
    """Check whether a member's backing CLI binary is installed on this host."""
    cli_cfg = entry.get("cli")
    binaries = probe.get("binaries") if isinstance(probe.get("binaries"), dict) else {}
    if isinstance(cli_cfg, dict):
        exe = cli_cfg.get("executable")
        fallback = cli_cfg.get("fallback_executable")
        if ident == "deepseek" or exe in ("deepseek", "ds"):
            ds_info = probe.get("deepseek") if isinstance(probe.get("deepseek"), dict) else {}
            chosen = ds_info.get("executable")
            if isinstance(chosen, str) and chosen:
                path = binaries.get(chosen) if chosen in binaries else chosen
            else:
                path = binaries.get("ds") or binaries.get("deepseek")
            return bool(path), path
        path = binaries.get(exe) if isinstance(exe, str) else None
        if not path and isinstance(fallback, str):
            path = binaries.get(fallback)
        return bool(path), path
    if isinstance(entry.get("web"), dict) or ident != "antigravity":
        # Non-CLI web media channels (google_flow / chatgpt_web) rely on ego-browser
        path = binaries.get("ego-browser")
        return bool(path), path
    # Desktop App PM (e.g. antigravity) has no CLI subprocess block; infer presence from agy companion CLI
    path = binaries.get("agy")
    return bool(path), path


def scan_local_clis(team: dict[str, Any] | None = None, team_path: Path | None = None) -> dict[str, Any]:
    """Read-only scan separating installed local CLIs from recommended CLIs to install."""
    data = load_team(team_path) if team is None else team
    probe = dispatch.probe_team(data)
    binaries = probe.get("binaries") if isinstance(probe.get("binaries"), dict) else {}
    installed_clis: list[dict[str, Any]] = []
    recommended_clis: list[dict[str, Any]] = []
    web_channels: list[dict[str, Any]] = []
    installed_families: set[str] = set()

    for ident, entry in data["members"].items():
        is_cli = isinstance(entry.get("cli"), dict)
        is_web = isinstance(entry.get("web"), dict) or (not is_cli and ident != "antigravity")
        installed, bin_path = _member_cli_installed(ident, entry, probe)
        if not is_cli:
            if is_web:
                web_channels.append({
                    "id": ident,
                    "name": entry.get("name") or ident,
                    "family": entry.get("family"),
                    "executable": "ego-browser",
                    "installed": installed,
                    "path": bin_path,
                    "in_team": entry.get("hidden") is not True,
                })
            continue
        item = {
            "id": ident,
            "name": entry.get("name") or ident,
            "family": entry.get("family"),
            "executable": entry["cli"]["executable"],
            "installed": installed,
            "path": bin_path,
            "in_team": entry.get("hidden") is not True,
            "paused": entry.get("paused") is True,
            "note": _CLI_RECOMMEND_NOTES.get(ident, "通用任务执行与复核"),
        }
        if installed:
            installed_clis.append(item)
            if isinstance(item["family"], str):
                installed_families.add(item["family"])
        else:
            recommended_clis.append(item)

    recommended_clis.sort(
        key=lambda item: (0 if item.get("family") not in installed_families else 1, item["id"])
    )
    for item in recommended_clis:
        item["cross_family_complement"] = item.get("family") not in installed_families

    return {
        "pm": resolve_active_pm(data, required=False),
        "installed_clis": installed_clis,
        "recommended_clis": recommended_clis,
        "web_channels": web_channels,
        "extras": {
            "swiftc": dispatch.resolve_bin("swiftc"),
            "ego-browser": binaries.get("ego-browser"),
            "adb": binaries.get("adb"),
        },
        "probe": probe,
    }


def _parse_member_tokens(raw_tokens: list[str] | None, team: dict[str, Any]) -> list[str]:
    resolved: list[str] = []
    for token in raw_tokens or []:
        for part in str(token).split(","):
            clean = part.strip()
            if not clean:
                continue
            mid = resolve_member_id(clean, team)
            if mid not in resolved:
                resolved.append(mid)
    return resolved


def _assert_no_symlink_path(path: Path) -> None:
    """Reject symlink target or symlinked parent components."""
    if path.is_symlink():
        raise ValueError(f"拒绝写入软链接配置文件: {path}")
    try:
        rel = path.relative_to(ROOT)
    except ValueError:
        if path.parent.is_symlink():
            raise ValueError(f"拒绝写入软链接父目录: {path.parent}")
        return
    cur = ROOT
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"拒绝写入包含软链接的路径: {cur}")


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def init_workspace(
    *,
    pm: str | None = None,
    dry_run: bool = False,
    members: list[str] | None = None,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    team_path: Path | None = None,
) -> dict[str, Any]:
    """Scan local CLIs and update config/team.json so only chosen team CLIs are visible."""
    target_path = Path(team_path) if team_path is not None else Path(TEAM_FILE)
    _assert_no_symlink_path(target_path)
    team = load_team(target_path)
    scan = scan_local_clis(team)
    probe = scan["probe"]

    explicit_members = _parse_member_tokens(members, team) if members is not None else None
    add_set = set(_parse_member_tokens(add, team))
    remove_set = set(_parse_member_tokens(remove, team))
    overlap = add_set & remove_set
    if overlap:
        raise ValueError(f"不能同时 --add 与 --remove 同一成员: {sorted(overlap)}")

    updated = json.loads(json.dumps(team, ensure_ascii=False))
    enabled: list[dict[str, Any]] = []
    hidden_out: list[dict[str, Any]] = []
    manually_paused: list[dict[str, Any]] = []
    detected_cli_ids = [item["id"] for item in scan["installed_clis"]]

    explicit_set = set(explicit_members) if explicit_members is not None else None
    if explicit_set is not None and (explicit_set & remove_set):
        raise ValueError(f"不能同时 --members 与 --remove 同一成员: {sorted(explicit_set & remove_set)}")
    if pm is not None:
        canonical_pm = resolve_member_id(pm, updated)
        if canonical_pm in remove_set:
            raise ValueError(f"不能同时 --pm 与 --remove 同一成员: {canonical_pm}")
        pm_entry = updated["members"].get(canonical_pm, {})
        if isinstance(pm_entry.get("web"), dict) or (
            not isinstance(pm_entry.get("cli"), dict) and canonical_pm != "antigravity"
        ):
            raise ValueError(f"--pm 必须指定 CLI 或桌面端主会话成员，不能是网页媒体渠道 {canonical_pm}")
        if explicit_set is not None:
            explicit_set.add(canonical_pm)
    else:
        canonical_pm = None

    for ident, entry in updated["members"].items():
        is_cli = isinstance(entry.get("cli"), dict)
        is_web = isinstance(entry.get("web"), dict) or (not is_cli and ident != "antigravity")
        exe_label = entry["cli"]["executable"] if is_cli else ("ego-browser" if is_web else "desktop-app")
        installed, bin_path = _member_cli_installed(ident, entry, probe)

        reason_str = str(entry.get("paused_reason") or "")
        was_auto_hidden = (
            reason_str.startswith(_AUTO_HIDDEN_PREFIX)
            or reason_str == _NOT_IN_TEAM_REASON
        )
        was_manually_paused = entry.get("paused") is True and not was_auto_hidden

        if ident in add_set or (canonical_pm is not None and ident == canonical_pm):
            entry.pop("paused", None)
            entry.pop("paused_reason", None)
            entry.pop("hidden", None)
        elif ident in remove_set:
            entry["paused"] = True
            entry["hidden"] = True
            if not was_manually_paused:
                entry["paused_reason"] = _NOT_IN_TEAM_REASON
        elif explicit_set is not None:
            if ident in explicit_set:
                entry.pop("paused", None)
                entry.pop("paused_reason", None)
                entry.pop("hidden", None)
            elif is_cli or not is_web:
                entry["paused"] = True
                entry["hidden"] = True
                if not was_manually_paused:
                    entry["paused_reason"] = (
                        _NOT_IN_TEAM_REASON if installed else f"{_AUTO_HIDDEN_PREFIX} ({exe_label})"
                    )
            elif not installed:
                entry["paused"] = True
                entry["hidden"] = True
                if not was_manually_paused:
                    entry["paused_reason"] = f"{_AUTO_HIDDEN_PREFIX} ({exe_label})"
        else:
            if not installed:
                entry["paused"] = True
                entry["hidden"] = True
                if not was_manually_paused:
                    entry["paused_reason"] = f"{_AUTO_HIDDEN_PREFIX} ({exe_label})"
            elif was_auto_hidden:
                entry.pop("paused", None)
                entry.pop("paused_reason", None)
                entry.pop("hidden", None)

        summary_item = {
            "id": ident,
            "name": entry.get("name") or ident,
            "family": entry.get("family"),
            "executable": exe_label,
            "path": bin_path,
            "installed": installed,
            "is_cli": is_cli,
        }
        if entry.get("hidden") is True:
            hidden_out.append(summary_item)
        elif entry.get("paused") is True:
            manually_paused.append({**summary_item, "reason": entry.get("paused_reason")})
        else:
            enabled.append(summary_item)

    enabled_cli_ids = [item["id"] for item in enabled if item["is_cli"]]
    if not enabled_cli_ids:
        if remove_set:
            raise ValueError("至少需要保留 1 个已启用的 CLI 成员，不能移除最后一个可用成员。")
        return {
            "ok": True,
            "dry_run": dry_run,
            "changed": False,
            "config": str(target_path),
            "pm": resolve_active_pm(team, required=False),
            "detected_cli_count": len(detected_cli_ids),
            "installed_clis": scan["installed_clis"],
            "recommended_clis": scan["recommended_clis"],
            "enabled": enabled,
            "manually_paused": manually_paused,
            "hidden": hidden_out,
            "extras": scan["extras"],
            "warning": "未检测到任何已安装的成员 CLI，已保持现有配置不变。请先安装至少一个 CLI 后重新运行 `python3 -B manage.py init`。",
        }

    # No static "pm" fallback in team.json; PM is always bound dynamically via sessions claim / COWORK_ACTIVE_PM.
    updated.pop("pm", None)
    chosen_pm = canonical_pm or resolve_active_pm(updated, required=False)
    if chosen_pm is None or updated["members"].get(str(chosen_pm), {}).get("hidden") is True or updated["members"].get(str(chosen_pm), {}).get("paused") is True:
        for candidate in _PM_FALLBACK_ORDER:
            if candidate in enabled_cli_ids:
                chosen_pm = candidate
                break
        else:
            chosen_pm = enabled_cli_ids[0]

    changed = updated != team
    if changed and not dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_path(target_path)
        fd, tmp_name = tempfile.mkstemp(prefix=".team.", suffix=".json", dir=str(target_path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(updated, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            load_team(tmp_path)
            _assert_no_symlink_path(target_path)
            os.replace(tmp_path, target_path)
            _fsync_dir(target_path.parent)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    active_families = sorted({
        str(m["family"]) for m in enabled if m["is_cli"] and m.get("family")
    })
    warning = None
    if len(active_families) == 1:
        warning = f"当前团队仅有 1 个模型家族（{active_families[0]}），建议再安装并加入至少 1 个跨家族 CLI 以启用独立只读复核。"

    return {
        "ok": True,
        "dry_run": dry_run,
        "changed": changed,
        "config": str(target_path),
        "pm": chosen_pm,
        "detected_cli_count": len(detected_cli_ids),
        "installed_clis": scan["installed_clis"],
        "recommended_clis": scan["recommended_clis"],
        "enabled": enabled,
        "manually_paused": manually_paused,
        "hidden": hidden_out,
        "extras": scan["extras"],
        "warning": warning,
    }


def _render_scan_lists(scan: dict[str, Any]) -> str:
    installed = scan["installed_clis"]
    recommended = scan["recommended_clis"]
    lines = ["=== 本机 CLI 扫描结果 ==="]
    lines.append(f"\n【1. 本机已有 CLI 清单（共 {len(installed)} 个）】")
    if installed:
        for idx, item in enumerate(installed, start=1):
            lines.append(
                f"  [{idx}] {item['name']} ({item['id']} / {item['executable']}) "
                f"· 家族: {item['family']} · {item['note']}"
            )
    else:
        lines.append("  （暂未检测到已安装的成员 CLI）")

    lines.append(f"\n【2. 推荐加入的 CLI 清单（本机未安装，共 {len(recommended)} 个）】")
    if recommended:
        for item in recommended:
            tag = " [推荐跨家族互补]" if item.get("cross_family_complement") else ""
            lines.append(
                f"  - {item['name']} ({item['id']} / {item['executable']}) "
                f"· 家族: {item['family']}{tag} · {item['note']}"
            )
    else:
        lines.append("  （受支持的全部 CLI 均已安装）")

    swiftc_ok = "可用" if scan["extras"].get("swiftc") else "未检测到 swiftc（可使用 Web 控制台）"
    lines.append(f"\n环境附检：macOS 胶囊 HUD (swiftc): {swiftc_ok}")
    return "\n".join(lines)


def _parse_selection_input(
    raw: str,
    options: list[dict[str, Any]],
    *,
    team: dict[str, Any] | None = None,
) -> list[str]:
    text = raw.strip()
    if not text or text.lower() in ("all", "*"):
        return [item["id"] for item in options]
    by_id = {item["id"].lower(): item["id"] for item in options}
    by_exe = {str(item["executable"]).lower(): item["id"] for item in options}
    by_name = {str(item.get("name") or "").lower(): item["id"] for item in options if item.get("name")}
    chosen: list[str] = []
    for part in re.split(r"[\s,，]+", text):
        if not part:
            continue
        if part.isdigit():
            idx = int(part)
            if not 1 <= idx <= len(options):
                raise ValueError(f"无效编号: {part}（有效范围 1-{len(options)}）")
            mid = options[idx - 1]["id"]
        else:
            key = part.lower()
            mid = by_id.get(key) or by_exe.get(key) or by_name.get(key)
            if mid is None and team is not None:
                try:
                    resolved = resolve_member_id(part, team)
                except ValueError:
                    resolved = None
                if resolved in by_id.values():
                    mid = resolved
            if mid is None:
                raise ValueError(f"未在已安装清单中找到成员: {part}")
        if mid not in chosen:
            chosen.append(mid)
    if not chosen:
        raise ValueError("至少需要选择 1 个 CLI 加入团队")
    return chosen


def run_init_interactive(
    *,
    pm: str | None = None,
    dry_run: bool = False,
    team_path: Path | None = None,
    input_fn=input,
    print_fn=print,
) -> dict[str, Any]:
    """Interactive onboarding: scan -> show installed & recommended lists -> ask team & PM."""
    target_path = Path(team_path) if team_path is not None else Path(TEAM_FILE)
    team = load_team(target_path)
    scan = scan_local_clis(team)
    print_fn(_render_scan_lists(scan))

    installed = scan["installed_clis"]
    if not installed:
        return init_workspace(pm=pm, dry_run=dry_run, team_path=target_path)

    print_fn("")
    raw_members = input_fn(
        "请选择要加入团队的 CLI（输入编号如 1,2，或直接回车全选本机已有 CLI）: "
    )
    selected_ids = _parse_selection_input(raw_members, installed, team=team)
    selected_items = [item for item in installed if item["id"] in selected_ids]

    chosen_pm = pm
    if chosen_pm is None:
        if len(selected_items) == 1:
            chosen_pm = selected_items[0]["id"]
            print_fn(f"已自动指派唯一团队成员 {selected_items[0]['name']} ({chosen_pm}) 担任 PM。")
        else:
            print_fn("\n已选入团队的成员：")
            for idx, item in enumerate(selected_items, start=1):
                lines_mark = " (默认)" if idx == 1 else ""
                print_fn(f"  [{idx}] {item['name']} ({item['id']} · 家族: {item['family']}){lines_mark}")
            raw_pm = input_fn(
                f"请指派哪位成员担任默认 PM（输入编号 1-{len(selected_items)}，直接回车默认 [1] {selected_items[0]['name']}）: "
            ).strip()
            if not raw_pm:
                chosen_pm = selected_items[0]["id"]
            else:
                picked = _parse_selection_input(raw_pm, selected_items, team=team)
                chosen_pm = picked[0]

    return init_workspace(
        pm=chosen_pm,
        dry_run=dry_run,
        members=selected_ids,
        team_path=target_path,
    )


def _render_init_summary(result: dict[str, Any], *, include_scan: bool = True) -> str:
    prefix = "[dry-run] " if result.get("dry_run") else ""
    enabled_cli = [m for m in result["enabled"] if m["is_cli"]]
    hidden_cli = [m for m in result["hidden"] if m["is_cli"]]
    lines = [_render_scan_lists(result), ""] if include_scan else [""]
    lines.append(f"{prefix}团队配置结果：")
    if enabled_cli:
        names = ", ".join(f"{m['name']} ({m['executable']})" for m in enabled_cli)
        lines.append(f"  ✓ 已加入团队（胶囊/控制台显示）({len(enabled_cli)}): {names}")
    if result.get("manually_paused"):
        names = ", ".join(f"{m['name']} ({m['executable']})" for m in result["manually_paused"])
        lines.append(f"  ⏸ 团队内手动暂停 ({len(result['manually_paused'])}): {names}")
    if hidden_cli:
        names = ", ".join(f"{m['name']} ({m['executable']})" for m in hidden_cli)
        lines.append(f"  - 未加入/未安装已隐藏 ({len(hidden_cli)}): {names}")
    lines.append(f"  当前指派 PM: {result['pm']}")
    if result.get("warning"):
        lines.append(f"  ! {result['warning']}")
    if result.get("dry_run"):
        lines.append("  （预览模式未写入文件；运行 `python3 -B manage.py init` 交互选择，或传 `--members ... --pm ...` 直接应用）")
    elif result.get("changed"):
        lines.append("  已写入 config/team.json。运行 `python3 -B manage.py ui` 或 `python3 -B manage.py pill start` 启动工作台。")
    else:
        lines.append("  config/team.json 已是最新，无需改动。")
    return "\n".join(lines)


def doctor(*, e2e: bool = False) -> dict[str, Any]:
    team = load_team()
    probe = dispatch.probe_team(team)
    deepseek_member = team["members"].get("deepseek")
    deepseek_active = isinstance(deepseek_member, dict) and deepseek_member.get("paused") is not True
    deepseek_levels = (
        deepseek_member["cli"].get("effort_levels", [])
        if isinstance(deepseek_member, dict) and isinstance(deepseek_member.get("cli"), dict)
        else []
    )
    patches = {lvl: (DEEPSEEK_PATCH_DIR / f"{lvl}.yml").is_file() for lvl in deepseek_levels}
    st = status()
    active_pm = st["pm"]
    required: list[str] = []
    for name in ("claude", "codex"):
        entry = team["members"].get(name)
        if isinstance(entry, dict) and entry.get("paused") is not True and isinstance(entry.get("cli"), dict):
            exe = entry["cli"]["executable"]
            if exe not in required:
                required.append(exe)
    has_active_web = any(
        isinstance(cfg, dict) and not isinstance(cfg.get("cli"), dict) and cfg.get("paused") is not True
        for cfg in team["members"].values()
    )
    if has_active_web:
        required.append("ego-browser")
    if deepseek_active:
        required.extend(["ds", "deepseek"])
    pm_cli = team["members"][active_pm].get("cli") if active_pm in team["members"] else None
    if pm_cli and pm_cli["executable"] not in required:
        required.append(pm_cli["executable"])
    required_binaries = {k: probe["binaries"].get(k) for k in required}
    binaries_ok = all(
        path for name, path in required_binaries.items() if name not in ("ds", "deepseek")
    ) and (not deepseek_active or bool(required_binaries.get("ds") or required_binaries.get("deepseek")))
    patches_ok = (not deepseek_active) or all(patches.values())
    ok = binaries_ok and patches_ok and all(d["exists"] for d in st["databases"].values())
    mcp_http = _http_mcp_health()
    result: dict[str, Any] = {
        "ok": ok and mcp_http["ok"],
        "mcp_http": mcp_http,
        "python": sys.version.split()[0],
        "config": str(TEAM_FILE),
        "deepseek_patches": patches,
        "binaries": probe["binaries"],
        "required_binaries": required_binaries,
        "databases": st["databases"],
    }
    if e2e:
        e2e_result = _http_mcp_e2e(mcp_http)
        result["e2e"] = e2e_result
        result["ok"] = result["ok"] and bool(e2e_result.get("ok"))
    return result


_CORE_PREFLIGHT_DIRS = frozenset({"src", "tests", "config", "tools"})
_CORE_PREFLIGHT_PREFIXES = ("src/", "tests/", "config/", "tools/")
_CORE_PREFLIGHT_FILES = frozenset({"manage.py"})
_IGNORED_NOISE_PARTS = frozenset({"__pycache__", ".venv", ".pytest_cache", ".mypy_cache", "node_modules"})
_IGNORED_NOISE_SUFFIXES = (".pyc", ".pyo")
_SECRET_MAX_BYTES = 512 * 1024
_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("openai_like_key", re.compile(r"\bsk-(?:proj-|live-)?[A-Za-z0-9_-]{24,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)


def _is_core_preflight_path(rel_path: str) -> bool:
    clean = rel_path.rstrip("/")
    if not clean:
        return False
    parts = clean.split("/")
    if any(part in _IGNORED_NOISE_PARTS for part in parts):
        return False
    if parts[-1] == ".DS_Store" or clean.endswith(_IGNORED_NOISE_SUFFIXES):
        return False
    return (
        clean in _CORE_PREFLIGHT_FILES
        or clean in _CORE_PREFLIGHT_DIRS
        or any(clean.startswith(prefix) for prefix in _CORE_PREFLIGHT_PREFIXES)
    )


def _scan_file_for_secrets(root: Path, rel_path: str) -> list[dict[str, Any]]:
    target = root / rel_path
    try:
        if target.is_symlink() or not target.is_file():
            return []
        if target.stat().st_size > _SECRET_MAX_BYTES:
            return []
        raw = target.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw:
        return []
    text = raw.decode("utf-8", errors="replace")
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in _SECRET_RULES:
            if pattern.search(line):
                findings.append({"file": rel_path, "line": line_no, "rule": rule_name})
    return findings


def git_preflight(root: Path = ROOT) -> dict[str, Any]:
    """Read-only preflight check for ignored core files, untracked core files, and obvious secrets."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        output = subprocess.check_output(
            [
                "git", "-C", str(root),
                "status", "--porcelain=v2", "--ignored=matching", "--untracked-files=all", "-z",
            ],
            env=env,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "root": str(root),
            "error": f"git status failed: {exc}",
            "hint": "确认目标目录是有效 Git 仓库且本机 git 可执行。",
        }

    records = output.split(b"\0")
    ignored_core: set[str] = set()
    untracked_core: set[str] = set()
    scan_candidates: set[str] = set()
    i = 0
    while i < len(records):
        record = records[i]
        if not record:
            i += 1
            continue
        if record.startswith(b"1 "):
            fields = record.split(b" ", 8)
            if len(fields) == 9:
                scan_candidates.add(os.fsdecode(fields[8]))
        elif record.startswith(b"2 "):
            fields = record.split(b" ", 9)
            if len(fields) == 10:
                scan_candidates.add(os.fsdecode(fields[9]))
                i += 1
        elif record.startswith(b"u "):
            fields = record.split(b" ", 10)
            if len(fields) == 11:
                scan_candidates.add(os.fsdecode(fields[10]))
        elif record.startswith(b"? "):
            rel = os.fsdecode(record[2:])
            if _is_core_preflight_path(rel):
                untracked_core.add(rel)
                scan_candidates.add(rel)
        elif record.startswith(b"! "):
            rel = os.fsdecode(record[2:])
            if _is_core_preflight_path(rel):
                target = root / rel.rstrip("/")
                if not target.is_symlink():
                    ignored_core.add(rel)
        i += 1

    secret_findings: list[dict[str, Any]] = []
    for rel in sorted(scan_candidates):
        secret_findings.extend(_scan_file_for_secrets(root, rel))

    ignored_list = sorted(ignored_core)
    untracked_list = sorted(untracked_core)
    ok = not ignored_list and not secret_findings
    hints: list[str] = []
    if ignored_list:
        hints.append("发现核心路径文件被 .gitignore 或全局 gitignore 忽略，请运行 git check-ignore -v <路径> 排查后再决定是否调整规则或强制纳入。")
    if secret_findings:
        hints.append("检测到疑似明文密钥或私钥，请先脱敏移除再继续提交。")
    result: dict[str, Any] = {
        "ok": ok,
        "root": str(root),
        "ignored_core_files": ignored_list,
        "untracked_core_files": untracked_list,
        "secret_findings": secret_findings,
    }
    if hints:
        result["hint"] = " ".join(hints)
    return result


def _parse_file_slice(spec: str) -> tuple[str, int | None, int | None]:
    m = re.match(r"^(.*):(\d+)-(\d+)$", spec.strip())
    if m:
        path_str, start_s, end_s = m.group(1), int(m.group(2)), int(m.group(3))
        if start_s < 1 or end_s < start_s:
            raise ValueError(f"无效的行号切片: {spec!r}")
        return path_str, start_s, end_s
    return spec.strip(), None, None


def pack_context(
    *,
    goal: str = "",
    files: list[str] | tuple[str, ...] = (),
    include_diff: bool = False,
    max_chars: int = 12000,
    out: str | Path | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Zero-token local context packer to prevent cold-start CLIs from scanning the whole repo."""
    if type(max_chars) is not int or max_chars < 500:
        raise ValueError("max_chars 须为 >= 500 的整数")
    root_resolved = Path(root).resolve()
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    header_sections: list[str] = ["# 精简派单上下文（pack-context）"]
    if goal.strip():
        header_sections.append(f"## 任务目标\n{goal.strip()}")

    file_sections: list[tuple[str, str]] = []
    for raw_spec in files:
        rel_str, start_line, end_line = _parse_file_slice(raw_spec)
        if not rel_str:
            raise ValueError("文件路径不能为空")
        candidate = (root_resolved / rel_str)
        if candidate.is_symlink():
            raise ValueError(f"禁止打包软链文件: {rel_str}")
        resolved = candidate.resolve()
        try:
            rel_norm = resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"文件路径超出工作区范围: {rel_str}") from exc
        if not resolved.is_file():
            raise ValueError(f"文件不存在: {rel_str}")
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        if start_line is not None and end_line is not None:
            selected = lines[start_line - 1 : end_line]
            header = f"{rel_norm}:{start_line}-{min(end_line, len(lines))}"
            body = "\n".join(f"{idx}: {line}" for idx, line in enumerate(selected, start=start_line))
        else:
            header = str(rel_norm)
            body = "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=1))
        file_sections.append((header, f"## 文件：{header}\n```\n{body}\n```"))

    git_sections: list[str] = []
    try:
        st = subprocess.check_output(
            ["git", "-C", str(root_resolved), "status", "--short"],
            env=env, stderr=subprocess.DEVNULL, text=True,
        ).strip()
        diff_stat = subprocess.check_output(
            ["git", "-C", str(root_resolved), "diff", "--stat"],
            env=env, stderr=subprocess.DEVNULL, text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        st, diff_stat = "", ""
    if st:
        git_sections.append(f"## Git Status\n```\n{st}\n```")
    if diff_stat:
        git_sections.append(f"## Git Diff Stat\n```\n{diff_stat}\n```")
    if include_diff:
        try:
            raw_diff = subprocess.check_output(
                ["git", "-C", str(root_resolved), "diff"],
                env=env, stderr=subprocess.DEVNULL, text=True,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            raw_diff = ""
        if raw_diff:
            diff_cap = max(1000, max_chars // 2)
            if len(raw_diff) > diff_cap:
                raw_diff = raw_diff[:diff_cap].rstrip() + f"\n... [diff 已截断，原始共 {len(raw_diff)} 字符]"
            git_sections.append(f"## Git Diff\n```diff\n{raw_diff}\n```")

    constraint = (
        "## 范围与控长约束\n"
        "仅基于上述切片作答，严禁全仓扫描无关文件；无缺陷仅回 APPROVE，"
        "有缺陷/改动仅列「位置｜结论｜实测证据」且总长<=600字，禁复述背景。"
    )
    # Prioritize goal and requested target files before git status/diff sections.
    ordered_sections = header_sections + [sec for _, sec in file_sections] + git_sections + [constraint]
    full_text = "\n\n".join(ordered_sections) + "\n"
    truncated = False
    if len(full_text) > max_chars:
        truncated = True
        tail = "\n\n... [上下文已按 max_chars 截断]\n\n" + constraint + "\n"
        budget = max(200, max_chars - len(tail))
        full_text = full_text[:budget].rstrip() + tail

    packed_files: list[str] = []
    omitted_files: list[str] = []
    for header, _ in file_sections:
        if f"## 文件：{header}\n" in full_text:
            packed_files.append(header)
        else:
            omitted_files.append(header)

    out_str: str | None = None
    if out is not None:
        out_path = Path(out)
        if out_path.is_symlink():
            raise ValueError(f"输出路径不能是软链: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(full_text, encoding="utf-8")
        out_str = str(out_path)

    return {
        "ok": True,
        "chars": len(full_text),
        "truncated": truncated,
        "files": packed_files,
        "omitted_files": omitted_files,
        "out": out_str,
        "content": full_text,
    }


def _gate_error_hint(cmd: str | None, reason: str) -> str:
    text = reason.lower()
    if "is paused" in text or "已暂停" in text:
        return "该成员当前在 config/team.json 中处于暂停状态；请改派其他可用成员，或待 Maintainer 批准后解除 paused。"
    if "verification evidence" in text:
        return "重新运行验证，把通过的 JSON 写入非空常规文件（不要用软链），再通过 --verify-evidence 传入。"
    if "authentication or captcha" in text:
        return "停止派单并报告认证或验证码问题。"
    if "same-family" in text or "author and reviewer must differ" in text:
        return "更换为与主写者不同且跨家族的审者。"
    if "pm author" in text:
        return "改由非 PM 成员主写；确需降级时提供非空原因及证据文件。"
    if "web-first review" in text:
        return "提供匹配作者、任务 ID、冻结文件及其哈希的有效 Web JSON 回执。"
    if "does not permit fallback" in text:
        return "图片和视频仅允许直接选择 Google Flow 或 ChatGPT Web，禁止降级。"
    if "known members" in text or "unknown task kind" in text or "invalid choice" in text:
        return "核对成员名称及任务类型，并使用命令 --help 中列出的有效值。"
    return f"检查 {cmd or 'gate'} 的参数和证据文件，运行对应命令 --help 后重试。"


def _build_gate_parser() -> Parser:
    parser = Parser(prog="cowork gate")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)

    for name in ("check-role", "check-delivery"):
        p = sub.add_parser(name)
        p.add_argument("--author", required=True)
        p.add_argument("--reviewer", required=True)
        p.add_argument("--pm")
        p.add_argument("--main-cli")
        p.add_argument("--main-session-id")
        p.add_argument("--fallback-reason")
        p.add_argument("--fallback-evidence")
        if name == "check-delivery":
            for option in ("task-dir", "author-log", "review-file"):
                p.add_argument("--" + option, required=True)
            p.add_argument("--platform", choices=gate.PLATFORMS, default="generic")
            p.add_argument("--task-kind", required=True, choices=gate.KINDS)
            p.add_argument("--web-receipt")
            p.add_argument("--require-matching-fingerprint", action="store_true")
            p.add_argument("--task-id", help="Defaults to the task directory name unless attempt-id is supplied")
            p.add_argument("--attempt-id", help="Exact dispatch attempt for acceptance attribution")
            p.add_argument("--verify-evidence", help="Passing runtime verification JSON (nonempty file, not a symlink)")

    d = sub.add_parser("check-dispatch")
    d.add_argument("--platform", default="generic", choices=gate.PLATFORMS)
    d.add_argument("--task-kind", required=True, choices=gate.KINDS)
    d.add_argument("--channel", required=True, choices=gate.ALL_DISPATCH_CHANNELS)
    d.add_argument("--fallback-reason", choices=gate.FALLBACK_REASONS)
    d.add_argument("--context-file")
    d.add_argument("--require-context-if-exists")

    r = sub.add_parser("check-review")
    r.add_argument("--platform", default="generic", choices=gate.PLATFORMS)
    r.add_argument("--task-kind", required=True, choices=gate.KINDS)
    r.add_argument("--author-family", required=True)
    r.add_argument("--reviewer-family", required=True)
    r.add_argument("--web-receipt")
    r.add_argument("--fallback-reason")
    r.add_argument("--expected-task-id")
    r.add_argument("--expected-frozen-file")

    s = sub.add_parser("check-skip")
    s.add_argument("--member", required=True)

    return parser


def _build_quota_parser() -> Parser:
    parser = Parser(prog="cowork quota")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    sub.add_parser("status")
    set_parser = sub.add_parser("set")
    set_parser.add_argument("--member", required=True)
    set_parser.add_argument("--reset-at", required=True)
    set_parser.add_argument("--reason", default="")
    clear_parser = sub.add_parser("clear")
    clear_parser.add_argument("--member", required=True)
    low_parser = sub.add_parser("low")
    low_parser.add_argument("--member", required=True)
    low_parser.add_argument("--reason", default="")
    low_parser.add_argument("--reset-at", default=None)
    clear_low_parser = sub.add_parser("clear-low")
    clear_low_parser.add_argument("--member", required=True)
    mode_parser = sub.add_parser("mode")
    mode_parser.add_argument("--member", required=True)
    mode_parser.add_argument("--mode", required=True)
    mode_parser.add_argument("--reset-at", default=None)
    mode_parser.add_argument("--duration", default=None)
    mode_parser.add_argument("--reason", default="")
    clear_mode_parser = sub.add_parser("clear-mode")
    clear_mode_parser.add_argument("--member", required=True)
    return parser


_QUOTA_PARSER = _build_quota_parser()


def quota_main(argv: list[str] | None = None) -> int:
    try:
        args = vars(_QUOTA_PARSER.parse_args(argv))
        command = args.pop("command")
        if command == "status":
            result = quota.list_cooldowns()
        elif command == "set":
            result = quota.set_cooldown(**args)
        elif command == "clear":
            result = quota.clear_cooldown(**args)
        elif command == "low":
            result = quota.set_low_quota(**args)
        elif command == "clear-low":
            result = quota.clear_low_quota(**args)
        elif command == "mode":
            result = quota.set_member_mode(**args)
        else:
            result = quota.clear_member_mode(**args)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "reason": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def gate_main(argv: list[str] | None = None) -> int:
    cmd = None
    try:
        parser = _build_gate_parser()
        args = vars(parser.parse_args(argv))
        cmd = args.pop("command")
        if cmd == "check-role":
            result = gate.check_role(**args)
        elif cmd == "check-delivery":
            result = gate.check_delivery(**args)
        elif cmd == "check-dispatch":
            result = gate.check_dispatch(**args)
        elif cmd == "check-skip":
            result = gate.check_skip_member(**args)
        else:
            args["web_receipt_path"] = args.pop("web_receipt")
            result = gate.check_review(**args)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "severity": "S2", "reason": str(exc),
                  "hint": _gate_error_hint(cmd, str(exc))}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def sessions_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sessions", description="活动主会话与 worker 会话绑定管理")
    sub = parser.add_subparsers(dest="command", required=True)
    claim = sub.add_parser("claim", help="声明当前主会话（之后同主会话派单可省略 main_cli/main_session_id）")
    claim.add_argument("--main-cli", required=True)
    claim.add_argument("--session-id", required=True)
    claim.add_argument("--json", action="store_true")
    status_p = sub.add_parser("status", help="查看当前活动主会话与 worker 绑定")
    status_p.add_argument("--json", action="store_true")
    usage_p = sub.add_parser("usage", help="汇总各绑定的 token 消耗与缓存命中（用于冷/热基线对比）")
    usage_p.add_argument("--json", action="store_true")
    tasks_p = sub.add_parser("tasks", help="查看任务下的 worker 会话及恢复状态")
    tasks_p.add_argument("--task-id")
    tasks_p.add_argument("--search", help="按任务 ID 或简报标题搜索")
    tasks_p.add_argument("--since", help="最早更新日期（上海时间 YYYY-MM-DD，含当日）")
    tasks_p.add_argument("--until", help="最晚更新日期（上海时间 YYYY-MM-DD，含当日）")
    tasks_p.add_argument("--limit", type=int, help="最多返回的会话记录数")
    tasks_p.add_argument("--prune", action="store_true")
    tasks_p.add_argument("--ttl-days", type=int)
    tasks_p.add_argument("--delete-task", dest="delete_task")
    tasks_p.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.command == "claim":
            identity = sessions.normalize_main_identity(args.main_cli, args.session_id)
            active = sessions.set_active_main(identity)
            result = {"ok": True, "active_main": active}
        elif args.command == "usage":
            result = {"ok": True, "usage": sessions.usage_summary()}
        elif args.command == "tasks":
            pruned = sessions.prune_task_sessions(args.ttl_days) if args.prune else 0
            deleted = False
            if args.delete_task:
                deleted = sessions.delete_task_session(args.delete_task)
                if not deleted:
                    result = {"ok": False, "reason": f"未找到 task 会话: {args.delete_task}"}
                else:
                    result = {"ok": True, "deleted": args.delete_task}
            else:
                tasks = sessions.search_task_sessions(
                    task_id=args.task_id, search=args.search, since=args.since,
                    until=args.until, limit=args.limit,
                )
                if args.task_id is not None and not tasks:
                    result = {"ok": False, "reason": f"未找到 task 会话: {args.task_id}"}
                elif args.task_id is not None:
                    result = {"ok": True, "task": tasks[0], "tasks": tasks}
                else:
                    result = {"ok": True, "tasks": tasks}
            if args.prune:
                result["pruned"] = pruned
        else:
            result = {
                "ok": True,
                "active_main": sessions.active_main_info(),
                "bindings": sessions.list_bindings(),
            }
    except (ValueError, OSError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "reason": str(exc), "hint": "运行 sessions status 核对活动主会话与绑定状态。"}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if not result["ok"]:
        print(result["reason"])
        return 1
    if args.command == "claim":
        active = result["active_main"]
        print(f"active main: {active['main_cli']} / {active['main_session_id']}")
        return 0
    if args.command == "usage":
        for row in result["usage"]:
            print(
                f"- {row['main_cli']}/{row['main_session_id']} -> {row['worker']}@{row['project_root']} "
                f"turns={row['turns']} input={row['input_tokens']} cached={row['cached_input_tokens']} "
                f"output={row['output_tokens']} cache_hit={row['cache_hit_ratio']}"
            )
        if not result["usage"]:
            print("(no usage records)")
        return 0
    if args.command == "tasks":
        if result.get("pruned"):
            print(f"pruned={result['pruned']}")
        if result.get("deleted"):
            print(f"deleted={result['deleted']}")
            return 0
        rows = result["tasks"]
        for row in rows:
            print(
                f"- {row.get('task_id')} -> {row.get('member')}/{row.get('protocol')} "
                f"mode={row.get('mode')} root={row.get('project_root')} "
                f"session={row.get('session_id')} status={row.get('status')} "
                f"attempts={row.get('attempt_count', 0)} context={row.get('context_tokens')} "
                f"file={row.get('session_file')} updated={row.get('updated_at')} "
                f"title={row.get('task_title') or '-'}"
            )
        if not rows:
            print("(no task sessions)")
        return 0
    active = result["active_main"]
    print(f"active main: {active['main_cli']} / {active['main_session_id']}" if active else "active main: (none)")
    for record in result["bindings"]:
        print(
            f"- {record.get('main_cli')}/{record.get('main_session_id')} -> "
            f"{record.get('worker')}@{record.get('project_root')} "
            f"session={record.get('session_id')} turns={record.get('turns')}"
        )
    return 0


def _monitor_payload(args: argparse.Namespace) -> dict[str, Any]:
    if type(args.limit) is not int or args.limit < 1:
        raise ValueError("--limit 必须是正整数")
    if isinstance(args.interval, bool) or args.interval <= 0:
        raise ValueError("--interval 必须是正数")
    window = None
    if args.open or args.dry_run:
        window = monitor.open_monitor_window(
            interval=args.interval,
            dry_run=bool(args.dry_run),
        )
    runs = monitor.list_runs(active_only=bool(args.active), limit=args.limit)
    result: dict[str, Any] = {
        "ok": True,
        "runs": runs,
        "text": monitor.format_runs(runs),
    }
    if window is not None:
        result["window"] = window
        if window.get("ok") is False:
            result["ok"] = False
    return result


def _monitor_follow(args: argparse.Namespace) -> int:
    if type(args.limit) is not int or args.limit < 1:
        raise ValueError("--limit 必须是正整数")
    if isinstance(args.interval, bool) or args.interval <= 0:
        raise ValueError("--interval 必须是正数")
    window = None
    if args.open or args.dry_run:
        window = monitor.open_monitor_window(
            interval=args.interval,
            dry_run=bool(args.dry_run),
        )
        if not args.json:
            if window.get("dry_run"):
                print(
                    f"[dry-run] monitor window session={window.get('session')} "
                    f"command={window.get('command')}",
                    flush=True,
                )
            elif window.get("ok") is False:
                print(f"[ERROR] {window.get('error')}", flush=True)
    try:
        while True:
            runs = monitor.list_runs(active_only=bool(args.active), limit=args.limit)
            text = monitor.format_runs(runs)
            if args.json:
                payload: dict[str, Any] = {"ok": True, "runs": runs, "text": text}
                if window is not None:
                    payload["window"] = window
                print(json.dumps(payload, ensure_ascii=False), flush=True)
            else:
                print(text, flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def _resume_executable(protocol: str, record: dict[str, Any], team: dict[str, Any]) -> str | None:
    if protocol == "deepseek":
        try:
            spec = dispatch._deepseek_spec(team)
            executable = dispatch.resolve_bin(spec["executable"], default_path=spec["default_path"])
            if not executable and spec.get("fallback_executable"):
                executable = dispatch.resolve_bin(spec["fallback_executable"])
            return executable or spec.get("default_path") or "ds"
        except Exception:
            return "ds"
    specs = dispatch._cli_specs(team)
    member = record.get("worker") or record.get("member")
    spec = specs.get(member) if isinstance(member, str) else None
    if spec is None:
        for key in (record.get("member"), record.get("worker_member"), record.get("worker")):
            if isinstance(key, str) and key in specs:
                spec = specs[key]
                break
    if spec is None:
        canonical = record.get("worker_member") or record.get("member")
        for candidate in specs.values():
            if candidate.get("member_id") == canonical:
                spec = candidate
                break
    if spec is not None:
        executable = dispatch.resolve_bin(spec["executable"], default_path=spec["default_path"])
        return executable or spec["executable"]
    return {
        "codex": "codex", "claude": "claude", "pi": "pi",
        "agy": "agy", "quick": "aws_quick", "grok": "grok",
        "doubao": "doubao", "codebuddy": "codebuddy",
    }.get(protocol)


def _record_matches_member(
    row: dict[str, Any],
    names: set[str],
    canonical: str | None,
    team: dict[str, Any],
) -> bool:
    for field in ("member", "worker", "worker_member"):
        value = row.get(field)
        if not isinstance(value, str):
            continue
        if value in names:
            return True
        if canonical:
            try:
                if resolve_member_id(value, team) == canonical:
                    return True
            except ValueError:
                pass
    return False


def resume_task(task_id: str, *, member: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    normalized = sessions.normalize_task_id(task_id)
    if normalized is None:
        raise ValueError("--task-id 不能为空")
    rows = sessions.list_task_sessions(task_id=normalized)
    if not rows:
        raise ValueError(f"未找到任务会话: {normalized}")
    team = load_team()
    if member:
        canonical = None
        try:
            canonical = resolve_member_id(member, team)
        except ValueError:
            canonical = None
        names = {member}
        if canonical:
            names.add(canonical)
        rows = [
            row for row in rows
            if _record_matches_member(row, names, canonical, team)
        ]
        if not rows:
            raise ValueError(f"任务 {normalized} 未找到成员 {member} 的会话")
    record = rows[0]
    protocol = record.get("protocol")
    if protocol not in (
        "codex", "deepseek", "claude", "pi", "agy", "quick", "grok",
        "doubao", "codebuddy",
    ):
        raise ValueError(f"任务 {normalized} 的会话协议不支持交互接管: {protocol!r}")
    session_id = record.get("session_id")
    if record.get("status") == "invalid":
        raise ValueError(f"任务 {normalized} 的会话已失效: {record.get('last_error') or '无有效 ID'}")
    if not sessions.is_valid_session_id(session_id):
        raise ValueError(f"任务 {normalized} 的会话 ID 无效: {session_id!r}")
    if protocol == "quick":
        raise ValueError(
            f'任务 {normalized} 的 quick 会话不支持交互终端接管；'
            f'请直接使用 aws_quick --conversation-id {session_id} "..." '
            f'或通过 dispatch_cli("aws_quick", ..., task_id=...) 续接'
        )
    cwd = record.get("cwd") or dispatch.DEFAULT_CWD
    if not isinstance(cwd, str) or not cwd:
        cwd = dispatch.DEFAULT_CWD
    resume_file = None
    try:
        if protocol == "pi":
            resume_file = dispatch._pi_resume_file(session_id, record, cwd)
        elif protocol == "agy":
            resume_file = dispatch._agy_resume_file(session_id)
        else:
            stored = record.get("session_file")
            if isinstance(stored, str) and stored:
                path = Path(stored)
                if not path.is_file():
                    raise ValueError(f"任务 {normalized} 的原生会话文件不存在: {stored}")
    except (ValueError, OSError) as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"任务 {normalized} 的原生会话校验失败: {exc}") from exc
    meta = {
        "model": record.get("model"),
        "effective_effort": record.get("effort"),
        "member": record.get("member") or record.get("worker"),
        "mode": record.get("mode"),
    }
    executable = _resume_executable(protocol, record, team)
    command = dispatch._interactive_command(
        protocol,
        executable=executable,
        meta=meta,
        cwd=cwd,
        session_id=session_id,
        resume=True,
        resume_file=resume_file,
    )
    result: dict[str, Any] = {
        "ok": True,
        "task_id": normalized,
        "member": record.get("member") or record.get("worker"),
        "protocol": protocol,
        "session_id": session_id,
        "cwd": cwd,
        "command": command,
        "resume_file": str(resume_file) if resume_file is not None else record.get("session_file"),
        "dry_run": bool(dry_run),
    }
    if dry_run:
        return result
    fields = terminal_io.open_new_terminal(command, activate=True)
    result["terminal"] = fields
    return result


def cleanup_state(*, stale_hours: float = 2.0, dry_run: bool = True) -> dict[str, Any]:
    if (type(stale_hours) not in (float, int) or not 0 < stale_hours <= sys.float_info.max / 3600):
        raise ValueError("--stale-hours 必须是正数")
    max_age_sec = stale_hours * 3600
    return {
        "ok": True,
        "dry_run": dry_run,
        "stale_hours": stale_hours,
        "stale_attempts": budget.reconcile_stale_attempts(max_age_sec=max_age_sec, dry_run=dry_run),
        "stale_runs": monitor.reconcile_dead_runs(max_age_sec=max_age_sec, dry_run=dry_run),
        "terminals_released": terminal_io.reap_stale_locks(dry_run=dry_run),
        "lock_files_removed": sessions.cleanup_stale_lock_files(dry_run=dry_run),
    }


def _ui_payload(open_browser: bool) -> dict[str, Any]:
    host = os.getenv("COWORK_MCP_HOST") or "127.0.0.1"
    port = os.getenv("COWORK_MCP_PORT") or "8765"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    url = f"http://{host}:{port}/dashboard"
    health = _http_mcp_health()
    running = health["running"]
    opened = False
    if open_browser and running and sys.platform == "darwin":
        opened = subprocess.run(["open", url], check=False).returncode == 0
    return {
        "ok": health["ok"] and (opened or not open_browser),
        "url": url, "running": running, "pid": health["pid"],
        "stale": health["stale"], "opened": opened,
    }


def guide_payload() -> dict[str, Any]:
    guide = load_guide()
    team = load_team()
    registry_path = (guide.get("projects") or {}).get("registry")
    registry_items: list[dict[str, Any]] = []
    registry_error: str | None = None
    if registry_path:
        try:
            raw = json.loads(Path(registry_path).read_text(encoding="utf-8"))
            for item in raw.get("projects", []):
                if isinstance(item, dict):
                    registry_items.append(
                        {
                            "slug": item.get("slug"),
                            "name": item.get("name"),
                            "kind": item.get("kind") or "personal",
                            "path": item.get("path"),
                            "managed": bool(item.get("managed", False)),
                        }
                    )
        except (OSError, ValueError, TypeError) as exc:
            registry_error = f"{type(exc).__name__}: {exc}"
    quota_snap = quota.list_cooldowns(prune=False)
    active_cooldowns = quota_snap.get("active") if isinstance(quota_snap.get("active"), dict) else {}
    dynamic_low = quota_snap.get("low_quota") if isinstance(quota_snap.get("low_quota"), dict) else {}
    availability = quota.member_availability(
        team, cooldowns=active_cooldowns, dynamic_low=dynamic_low,
    )
    members = {
        ident: {
            "name": cfg.get("name"),
            "family": cfg.get("family"),
            "channel": cfg.get("channel"),
            "aliases": list(cfg.get("aliases", ())),
            "paused": bool(cfg.get("paused", False)),
            "paused_reason": cfg.get("paused_reason"),
            "quota_status": cfg.get("quota_status"),
            "quota_note": cfg.get("quota_note"),
            "cooldown": active_cooldowns.get(ident),
            "availability": availability.get(ident),
        }
        for ident, cfg in team["members"].items()
    }
    return {
        "ok": True,
        "guide": guide,
        "team": {"pm": resolve_active_pm(team, required=False), "members": members},
        "project_registry": {
            "path": registry_path,
            "projects": registry_items,
            "error": registry_error,
        },
    }


def render_guide(payload: dict[str, Any]) -> str:
    guide = payload["guide"]
    team = payload["team"]
    lines = [f"# {guide.get('title', 'Agent Guide')}", ""]
    if guide.get("priority"):
        lines.extend(["## 规则优先级", " > ".join(guide["priority"]), ""])
    for section in guide["sections"]:
        lines.append(f"## {section['title']}")
        for item in section["items"]:
            lines.append(item if item[:1].isdigit() else f"- {item}")
        lines.append("")
    lines.append("## 成员与可用性（实时来自 config/team.json）")
    lines.append(f"- PM: {team['pm']}")
    for ident, member in team["members"].items():
        suffix = ""
        if member["aliases"]:
            suffix += f" aliases={','.join(member['aliases'])}"
        avail = member.get("availability") if isinstance(member.get("availability"), dict) else {}
        state = avail.get("state")
        if member["paused"] or state == "paused":
            suffix += f" [PAUSED: {member.get('paused_reason') or avail.get('reason') or ''}]"
        elif state == "cooldown":
            reset_at = avail.get("available_at") or ""
            reason = avail.get("reason") or ""
            detail = f"until {reset_at}" + (f" ({reason})" if reason else "")
            suffix += f" [COOLDOWN: {detail.strip()}]"
        elif state == "low_quota":
            reason = avail.get("reason") or ""
            reset_at = avail.get("available_at")
            detail = reason + (f" | reset_at={reset_at}" if reset_at else "")
            suffix += f" [LOW QUOTA: {detail.strip()}]"
        lines.append(
            f"- {ident} | {member['name']} | family={member['family']} | channel={member['channel']}{suffix}"
        )
    lines.append("")
    notes = guide.get("team_notes") or {}
    if notes.get("dispatch"):
        lines.extend(["## 派单备忘", *[f"- {item}" for item in notes["dispatch"]], ""])
    if notes.get("effort_routing"):
        lines.extend(["## 思考档路由", notes["effort_routing"], ""])
    if notes.get("orca_bots"):
        lines.extend(["## Orca Bot 通道备注（独立作用域，不并入 team.json）", *[f"- {item}" for item in notes["orca_bots"]], ""])
    commands = guide.get("commands") or []
    if commands:
        lines.extend(["## 命令速查", *[f"- {item}" for item in commands], ""])
    projects = guide.get("projects") or {}
    if projects:
        lines.append("## 项目索引")
        for note in projects.get("notes", []):
            lines.append(f"- {note}")
        if projects.get("registry"):
            lines.append(f"- 注册表：`{projects['registry']}`")
        registry = payload.get("project_registry") or {}
        if registry.get("error"):
            lines.append(f"- 项目清单读取失败：{registry['error']}")
        elif registry.get("projects"):
            for kind in ("personal", "work"):
                group = [item for item in registry["projects"] if item.get("kind") == kind]
                if not group:
                    continue
                lines.append(f"### {kind}")
                for item in group:
                    lines.append(
                        f"- `{item.get('slug')}` | {item.get('name')} | `{item.get('path')}`"
                        + ("" if item.get("managed") else " | 未接入 manage.py")
                    )
        for item in projects.get("commands", []):
            lines.append(f"- `{item}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


_COWORK_EPILOG = """常用协作入口（Agent 进仓先跑 --help，子命令参数查 `manage.py <子命令> --help`）：
  1. 环境体检 : status --json | doctor | check --json
  2. 派单门禁 : gate check-role --author <A> --reviewer <B> [--pm <PM>]
               gate check-dispatch ... | gate check-review ... | gate check-delivery ...
  3. 额度管理  : quota status|set|clear
  4. 省额度打包: pack-context --goal "..." --files a.py:1-80 --out /tmp/brief.md
  5. 提交预检 : git-preflight --json
  6. Agent 指南: guide [--json]  # 规则、分工、团队可用性与项目索引统一输出
  7. 会话绑定 : sessions claim --main-cli <cli> --session-id <id> | sessions status [--json]
  8. 角色任务 : taxonomy [--json]  # 角色职责与工作任务枚举（代码真源）
  9. 派单用量 : budget [--day YYYY-MM-DD] [--json]  # 当日用量账本与可选预算状态
 10. 路由推荐 : route --member <m> --task-kind <k> [--effort <lvl>] [--json]  # 只读诊断，成本统计用 route --report [--json]
 11. 实时监控 : monitor [--follow] [--open] [--active] [--limit 20] [--interval 1.0] [--dry-run] [--json]
 12. 一键接管 : resume --task-id <id> [--member <m>] [--dry-run] [--json]
 13. 任务记录 : pm export-thread --task-id <id> [--out <path>] [--json]
 14. 清理预览 : cleanup --dry-run [--json]
 15. 实时控制台 : ui [--open] [--json]
 16. 顶部胶囊 : pill {start,stop,status,restart,build,autostart} [--json] [--force] [--foreground] [--server-url URL] [--expanded] [--select-member ID] [--offset PX] [--edge top|left|right] [--enable|--disable|--status]"""


def _build_pill_parser() -> Parser:
    parser = Parser(prog="cowork pill")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    for name in ("start", "stop", "status", "restart", "build", "autostart"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
        if name == "autostart":
            group = p.add_mutually_exclusive_group()
            group.add_argument("--enable", action="store_true", help="开启 macOS 登录自动启动胶囊")
            group.add_argument("--disable", action="store_true", help="关闭并移除登录自启 LaunchAgent")
            group.add_argument("--status", action="store_true", help="查看当前登录自启状态（默认）")
            p.add_argument("--server-url", default=pill_manager.DEFAULT_SERVER_URL,
                           help="自启时连接的本机 Co-Work HTTP 服务地址")
            p.add_argument("--edge", default="top",
                           help="自启默认停靠边：top / left / right")
        if name in ("start", "restart", "build"):
            p.add_argument("--force", action="store_true", help="强制重新编译胶囊二进制")
        if name in ("start", "restart"):
            p.add_argument("--foreground", action="store_true",
                           help="前台运行胶囊进程（Ctrl+C 退出）")
            p.add_argument("--server-url", default=pill_manager.DEFAULT_SERVER_URL,
                           help="本机 Co-Work HTTP 服务地址（默认 http://127.0.0.1:8765）")
            p.add_argument("--expanded", action="store_true",
                           help="启动时直接展开胶囊，便于实机视觉验收")
            p.add_argument("--select-member", dest="selected_member", default=None,
                           help="启动时直接展开指定成员的详情浮卡")
            p.add_argument("--offset", default=None,
                           help="本次启动临时水平偏移（像素，不写入 UserDefaults）")
            p.add_argument("--edge", default=None,
                           help="胶囊停靠边：top（顶部横排）/ left（左侧竖排）/ right（右侧竖排）")
            p.add_argument("--demo-fly", dest="demo_fly", default=None,
                           help="静默期纸飞机预览飞行动画目标成员（仅视觉验收）")
            p.add_argument("--demo-bubble", dest="demo_bubble", default=None,
                           help="静默期小尖角对话气泡预览目标成员（仅视觉验收）")
            p.add_argument("--demo-bot", dest="demo_bot", default=None,
                           help="强制指定成员（或 all）进入像素小宠态便于验收")
        if name == "stop":
            p.add_argument("--timeout", type=float, default=pill_manager.STOP_TIMEOUT_SEC,
                           help="SIGTERM 后等待优雅退出的秒数（默认 5.0）")
    return parser


_PILL_PARSER = _build_pill_parser()


def _render_pill_result(command: str | None, result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"[ERROR] {result.get('reason', 'pill 操作失败')}"
    if command == "status":
        state = "running" if result.get("running") else "stopped"
        return (
            f"pill {state} pid={result.get('pid')} stale={result.get('stale')} "
            f"server_url={result.get('server_url')} binary={result.get('binary')}"
        )
    if command == "build":
        return (
            f"pill build built={result.get('built')} up_to_date={result.get('up_to_date')} "
            f"binary={result.get('binary')} source_sha256={result.get('source_sha256')}"
        )
    if command == "stop":
        return (
            f"pill stopped={result.get('stopped')} pid={result.get('pid')} "
            f"forced={result.get('forced')}"
        )
    if command == "autostart":
        return (
            f"pill autostart enabled={result.get('enabled')} label={result.get('label')} "
            f"plist={result.get('plist')}"
        )
    if command in ("start", "restart"):
        return (
            f"pill running={result.get('running')} pid={result.get('pid')} "
            f"started={result.get('started')} reused={result.get('reused')} "
            f"server_url={result.get('server_url')}"
        )
    return json.dumps(result, ensure_ascii=False)


def pill_main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    wants_json = "--json" in args_list
    command = None
    try:
        args = vars(_PILL_PARSER.parse_args(args_list))
        command = args.pop("command")
        wants_json = bool(args.get("json"))
        if command == "status":
            result = pill_manager.pill_status()
        elif command == "build":
            result = pill_manager.build_pill(force=args["force"])
        elif command == "start":
            start_kwargs: dict[str, Any] = {
                "server_url": args["server_url"],
                "force_rebuild": args["force"],
                "foreground": args["foreground"],
                "initially_expanded": args["expanded"],
            }
            if args.get("selected_member") is not None:
                start_kwargs["selected_member"] = args["selected_member"]
            if args.get("offset") is not None:
                start_kwargs["offset"] = args["offset"]
            if args.get("edge") is not None:
                start_kwargs["edge"] = args["edge"]
            if args.get("demo_fly") is not None:
                start_kwargs["demo_fly"] = args["demo_fly"]
            if args.get("demo_bubble") is not None:
                start_kwargs["demo_bubble"] = args["demo_bubble"]
            if args.get("demo_bot") is not None:
                start_kwargs["demo_bot"] = args["demo_bot"]
            result = pill_manager.start_pill(**start_kwargs)
        elif command == "stop":
            result = pill_manager.stop_pill(timeout_sec=args["timeout"])
        elif command == "autostart":
            if args.get("enable"):
                result = pill_manager.install_autostart(
                    server_url=args["server_url"],
                    edge=args["edge"],
                )
            elif args.get("disable"):
                result = pill_manager.uninstall_autostart()
            else:
                result = pill_manager.autostart_status()
        else:
            restart_kwargs: dict[str, Any] = {
                "server_url": args["server_url"],
                "force_rebuild": args["force"],
                "foreground": args["foreground"],
                "initially_expanded": args["expanded"],
            }
            if args.get("selected_member") is not None:
                restart_kwargs["selected_member"] = args["selected_member"]
            if args.get("offset") is not None:
                restart_kwargs["offset"] = args["offset"]
            if args.get("edge") is not None:
                restart_kwargs["edge"] = args["edge"]
            if args.get("demo_fly") is not None:
                restart_kwargs["demo_fly"] = args["demo_fly"]
            if args.get("demo_bubble") is not None:
                restart_kwargs["demo_bubble"] = args["demo_bubble"]
            if args.get("demo_bot") is not None:
                restart_kwargs["demo_bot"] = args["demo_bot"]
            result = pill_manager.restart_pill(**restart_kwargs)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {
            "ok": False,
            "reason": str(exc),
            "hint": "检查 src/cowork/pill/CoWorkPill.swift、swiftc 与 state/bin 写权限后重试。",
        }
    if wants_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_render_pill_result(command, result))
    return 0 if result.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cowork",
        description="The Co-Work Compendium 多模型协作与 Code-First 门禁 CLI",
        epilog=_COWORK_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    from . import pm
    pm.configure(sub.add_parser("pm", help="任务卡、派单进度、成本和返修"))
    for name, help_text in (
        ("init", "首次安装引导：扫描本机已有 CLI + 推荐清单，交互选择加入团队的成员与默认 PM"),
        ("status", "查看团队成员配置、活跃 PM、状态目录概览"),
        ("check", "只读语法审计 + 自动切 .venv 运行全量单测（0 skip 硬红绿灯）"),
        ("doctor", "体检本机必需 CLI、DeepSeek 思考档补丁与 HTTP MCP 健康状态"),
        ("git-preflight", "提交前安全预检（核心路径变更检查与密钥泄露扫描）"),
        ("guide", "输出 Agent 协作指南（规则、门禁、团队可用性与项目入口）"),
        ("taxonomy", "输出角色职责与工作任务枚举（代码真源）"),
        ("budget", "查看当日派单用量账本与可选预算状态（当前未配置额度）"),
        ("route", "按配置推荐思考档或查看任务成本报表"),
        ("ui", "显示实时控制台地址，使用 --open 打开浏览器"),
        ("cleanup", "安全回收僵尸 running 与过期会话锁文件"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true")
        if name == "init":
            p.add_argument("--dry-run", action="store_true", help="仅扫描并展示已有/推荐 CLI 清单，不修改 config/team.json")
            p.add_argument("--yes", "-y", action="store_true", help="非交互模式：自动启用本机已安装 CLI 并隐藏未安装 CLI")
            p.add_argument("--members", nargs="+", help="显式指定加入团队的成员列表（空格或逗号分隔）；其余 CLI 自动隐藏")
            p.add_argument("--pm", help="显式指定默认 PM 成员")
            p.add_argument("--add", nargs="+", default=None, help="在当前团队基础上增量加入显示的成员")
            p.add_argument("--remove", nargs="+", default=None, help="从团队中移出（隐藏并暂停）的成员")
        if name == "status":
            p.add_argument("--main-cli")
            p.add_argument("--main-session-id")
        if name == "doctor":
            p.add_argument("--e2e", action="store_true", help="执行分层 HTTP MCP 并发压测与非阻塞契约校验")
        if name == "budget":
            p.add_argument("--day", help="指定账本日期 YYYY-MM-DD（默认今天）")
        if name == "route":
            p.add_argument("--report", action="store_true", help="按任务汇总成本和验收结果")
            p.add_argument("--member")
            p.add_argument("--task-kind", choices=gate.KINDS)
            p.add_argument("--effort", help="显式指定思考档")
        if name == "ui":
            p.add_argument("--open", action="store_true", help="在 macOS 浏览器中打开实时控制台")
        if name == "cleanup":
            p.add_argument("--stale-hours", type=float, default=2.0,
                           help="running 尝试超过该小时数视为僵尸（默认 2）")
            p.add_argument("--dry-run", action="store_true", help="只统计将回收的项目，不改动状态")
    sub.add_parser("gate", add_help=False, help="跨家族角色、派单、审稿与交付证据硬门禁（子命令见 gate --help）")
    sub.add_parser("quota", add_help=False, help="成员额度冷却窗口管理（status/set/clear）")
    sub.add_parser("sessions", add_help=False, help="活动主会话与 worker 会话绑定管理（claim/status）")
    sub.add_parser("pill", add_help=False, help="macOS 原生顶部悬浮胶囊生命周期管理（start/stop/status/restart/build）")
    monitor_p = sub.add_parser("monitor", help="查看活跃与最近派单实时监控（真实 token、缓存率与接管命令）")
    monitor_p.add_argument("--follow", action="store_true", help="持续刷新监控看板")
    monitor_p.add_argument("--open", action="store_true", help="打开/复用单个固定 cowork-monitor 监控窗")
    monitor_p.add_argument("--active", action="store_true", help="仅显示仍在运行的 run")
    monitor_p.add_argument("--limit", type=int, default=20, help="最多显示的 run 数量（默认 20）")
    monitor_p.add_argument("--interval", type=float, default=1.0, help="刷新间隔秒数（默认 1.0）")
    monitor_p.add_argument("--dry-run", action="store_true", help="只预览监控窗命令，不创建窗口")
    monitor_p.add_argument("--json", action="store_true")
    resume_p = sub.add_parser("resume", help="校验原生会话并打开单个 Terminal 接管任务会话")
    resume_p.add_argument("--task-id", required=True)
    resume_p.add_argument("--member")
    resume_p.add_argument("--dry-run", action="store_true", help="只输出接管命令预览，不弹终端窗口")
    resume_p.add_argument("--json", action="store_true")
    pack_p = sub.add_parser("pack-context", help="纯本地 0-token 打包精简派单上下文（git diff + 指定文件切片）")
    pack_p.add_argument("--goal", default="", help="简短任务目标说明")
    pack_p.add_argument("--files", nargs="*", default=[], help="目标文件或切片（path 或 path:start-end）")
    pack_p.add_argument("--include-diff", action="store_true", help="附带截断后的 git diff")
    pack_p.add_argument("--max-chars", type=int, default=12000, help="输出字符硬上限（默认 12000）")
    pack_p.add_argument("--out", help="写入目标简报文件路径（省略则打印内容）")
    pack_p.add_argument("--json", action="store_true", help="以 JSON 格式输出元数据")

    args, rest = parser.parse_known_args(argv)
    if args.command == "gate":
        return gate_main(rest)
    if args.command == "quota":
        return quota_main(rest)
    if args.command == "sessions":
        return sessions_main(rest)
    if args.command == "pill":
        return pill_main(rest)
    if rest:
        parser.error("unrecognized arguments: " + " ".join(rest))

    try:
        if args.command == "pm":
            result = pm.run(args)
            if args.action == "export-thread" and not args.out and not args.json:
                print(result["content"], end="")
                return 0
        elif args.command == "init":
            interactive = (
                not args.yes
                and not args.dry_run
                and not args.json
                and not args.members
                and not args.add
                and not args.remove
                and sys.stdin.isatty()
            )
            if interactive:
                result = run_init_interactive(pm=args.pm, dry_run=False)
            else:
                result = init_workspace(
                    pm=args.pm,
                    dry_run=args.dry_run,
                    members=args.members,
                    add=args.add,
                    remove=args.remove,
                )
            if not args.json:
                print(_render_init_summary(result, include_scan=not interactive))
                return 0
        elif args.command == "status":
            result = status(args.main_cli, args.main_session_id)
        elif args.command == "doctor":
            result = doctor(e2e=args.e2e)
        elif args.command == "git-preflight":
            result = git_preflight()
        elif args.command == "guide":
            payload = guide_payload()
            if args.json:
                result = payload
            else:
                print(render_guide(payload), end="")
                return 0
        elif args.command == "taxonomy":
            payload = taxonomy_payload()
            if args.json:
                result = {"ok": True, **payload}
            else:
                for spec in payload["roles"]:
                    print(f"{spec['role']}: {spec['label']} — {spec['responsibility']}")
                print()
                for task in payload["tasks"]:
                    print(f"{task['kind']} ({task['group']}): {task['label']} — {task['responsibility']}")
                return 0
        elif args.command == "budget":
            result = budget.budget_status(day=args.day)
            if args.json:
                pass
            else:
                summary = result["summary"]
                totals = summary["totals"]
                print(f"day={result['day']} enforce={result['enforce']}")
                print(
                    f"totals: calls={totals['calls']} input_tokens={totals['input_tokens']} "
                    f"cached={totals['cached_input_tokens']} output_tokens={totals['output_tokens']}"
                )
                for member, row in sorted(summary["by_member"].items()):
                    print(
                        f"- {member}: calls={row['calls']} input={row['input_tokens']} "
                        f"output={row['output_tokens']} cached={row['cached_input_tokens']}"
                    )
                print(f"remaining: {json.dumps(result['remaining'], ensure_ascii=False)}")
                return 0
        elif args.command == "route" and args.report:
            if any((args.member, args.task_kind, args.effort)):
                parser.error("--report 不能与单项路由参数一起使用")
            result = router.cost_efficiency_report()
            if not args.json:
                for key, value in result.items():
                    if key == "quality_matrix":
                        for row in value:
                            print(" ".join(f"{k}={v}" for k, v in row.items()))
                    elif key != "ok":
                        print(f"{key}={value}")
                return 0
        elif args.command == "route":
            if not args.member or not args.task_kind:
                parser.error("route 需要 --member 和 --task-kind，或使用 --report")
            result = router.recommend_route(
                load_team(), args.member, args.task_kind, explicit_effort=args.effort,
            )
            if not args.json:
                print(
                    f"{result['member']} {result['task_kind']} model={result['model']} "
                    f"effort={result['effort']} next={result['next_effort']} reason={result['reason']}"
                )
                print("ladder=" + ",".join(result["ladder"]))
                return 0
        elif args.command == "ui":
            result = _ui_payload(args.open)
            if not args.json:
                print(result["url"])
            if not result["running"] or result["stale"]:
                print("服务未运行或代码已更新，请先运行 bash tools/restart_cowork_http_mcp.sh", file=sys.stderr)
            if not args.json:
                return 0 if result["ok"] else 1
        elif args.command == "cleanup":
            result = cleanup_state(stale_hours=args.stale_hours, dry_run=args.dry_run)
            if not args.json:
                prefix = "[dry-run] " if args.dry_run else ""
                print(prefix + " ".join(f"{key}={result[key]}" for key in (
                    "stale_attempts", "stale_runs", "terminals_released", "lock_files_removed",
                )))
                return 0
        elif args.command == "monitor":
            if args.follow:
                return _monitor_follow(args)
            result = _monitor_payload(args)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(result["text"])
                window = result.get("window")
                if window is not None and window.get("dry_run"):
                    print(
                        f"[dry-run] monitor window session={window.get('session')} "
                        f"command={window.get('command')}"
                    )
                elif window is not None and window.get("ok") is False:
                    print(f"[ERROR] {window.get('error')}")
                elif window is not None:
                    print(
                        f"monitor window session={window.get('session')} "
                        f"reused={window.get('reused')} attached={window.get('attached')}"
                    )
            return 0 if result["ok"] else 1
        elif args.command == "resume":
            result = resume_task(args.task_id, member=args.member, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(result["command"])
            return 0 if result["ok"] else 1
        elif args.command == "pack-context":
            result = pack_context(
                goal=args.goal,
                files=args.files,
                include_diff=args.include_diff,
                max_chars=args.max_chars,
                out=args.out,
            )
            if not args.json and not args.out:
                print(result["content"], end="")
                return 0
            if args.out:
                result = {k: v for k, v in result.items() if k != "content"}
        else:
            result = check()
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        hints = {
            "init": "检查 config/team.json 权限与本机 PATH 配置。",
            "pm": "检查任务编号、角色与验收记录",
            "status": "检查 config/team.json 的格式，以及 state 下配置的数据库是否可读。",
            "check": "先运行 status --json 排查配置和状态目录，再检查当前 Python 能否启动 unittest。",
            "doctor": "先运行 status --json 排查配置，再检查 PATH 和 config/deepseek_patches/。",
            "git-preflight": "确认当前目录是有效 Git 仓库且 git 命令可执行。",
            "guide": "检查 config/guide.json 与 config/team.json 的格式和可读性。",
            "taxonomy": "检查 src/cowork/taxonomy.py 的角色与任务枚举定义。",
            "budget": "检查 state/usage/ledger.jsonl 与 config/team.json 的 budget 配置。",
            "route": "核对成员、task_kind 与能力表/账本配置。",
            "ui": "请先运行 bash tools/restart_cowork_http_mcp.sh",
            "cleanup": "核对 --stale-hours 参数以及 state 下账本与会话锁目录的权限。",
            "monitor": "先运行 status --json 或检查 state/monitor/ 权限；--limit 须为正整数、--interval 须为正数。",
            "resume": "先运行 sessions tasks --task-id <id> --json 核对任务会话与原生会话文件，再重试。",
            "pack-context": "核对 --files 路径是否在工作区内且为非软链常规文件，--max-chars 须 >= 500。",
        }
        result = {"ok": False, "reason": str(exc), "hint": hints[args.command]}
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return 0 if result["ok"] else 1
