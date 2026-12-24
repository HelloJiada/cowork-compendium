"""Thin stdio/HTTP MCP Server delegating all logic to cowork.dispatch, gate, reviews, and monitor."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Literal

from . import dashboard
from . import cli as _cli
from . import budget as _budget
from . import dispatch as _dispatch
from . import gate as _gate
from . import monitor as _monitor
from . import quota as _quota
from . import reviews as _reviews
from . import router as _router

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer
from mcp.types import ToolAnnotations

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="[cowork-mcp] %(levelname)s: %(message)s",
)

mcp = _MCPServer("cowork-bridge")
dashboard.register_routes(mcp)

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
)
_NON_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
)


@mcp.tool(annotations=_READ_ONLY)
def probe_team() -> dict:
    """检查本机 CLI 可执行路径，不验证模型凭据或额度。"""
    return _dispatch.probe_team()


@mcp.tool(annotations=_READ_ONLY)
def budget_status(day: str | None = None) -> dict:
    """查看当日派单用量账本及可选预算状态（默认无额度限制，只读）。"""
    return _control(_budget.budget_status, day=day)


@mcp.tool(annotations=_READ_ONLY)
def monitor_runs(active_only: bool = False, limit: int = 20) -> dict:
    """只读查看活跃与最近派单实时监控（真实 token/缓存率、最新进度与一键接管命令）。"""
    try:
        runs = _monitor.list_runs(active_only=active_only, limit=limit)
        return {
            "ok": True,
            "runs": runs,
            "text": _monitor.format_runs(runs),
        }
    except _ERRORS as exc:
        return {"ok": False, "reason": str(exc)}


@mcp.tool(annotations=_READ_ONLY)
def recommend_route(member: str, task_kind: str, explicit_effort: str | None = None) -> dict:
    """按模型能力和配置推荐思考档，验收历史仅供只读诊断。"""
    return _control(_router.recommend_route, member=member, task_kind=task_kind, explicit_effort=explicit_effort)


@mcp.tool(annotations=_NON_DESTRUCTIVE)
async def dispatch_cli(
    member: Literal["claude", "claude_adb", "codex_ro", "codex_rw", "deepseek_ro", "deepseek_rw", "agy_ro", "agy_rw", "gemini_pi", "aws_quick", "grok_ro", "grok_rw", "doubao_ro", "doubao_rw", "codebuddy_ro", "codebuddy_rw"],
    prompt: str,
    cwd: str = _dispatch.DEFAULT_CWD,
    timeout_sec: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | None = None,
    add_dirs: list[str] | None = None,
    allowed_tools: list[str] | None = None,
    attach_paths: list[str] | None = None,
    skip_standard_prompt: bool = False,
    allow_cache: bool = False,
    terminal: bool = False,
    allow_self_cli: bool = False,
    max_return_chars: int | None = None,
    context_files: list[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    fresh_session: bool = False,
    task_id: str | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> str:
    """[仅限短任务 <45s] 默认走原生非交互流（terminal=False，真只读沙箱 + 真实 usage 与 monitor 事件；需可见终端时显式 terminal=True）同步派单给本机白名单 CLI（含 claude/codex_ro/codex_rw/deepseek_ro/deepseek_rw/antigravity/gemini_pi/aws_quick/grok_ro/grok_rw；支持 context_files/include_diff 自动 0-token 切片打包）。deepseek_ro 恒只读；deepseek_rw 仅 code/script 明确实施任务且通过真实 deepseek 身份、跨家族 reviewer、PM 与配额门禁后才用 workspace-write，且不追加目录。AWS Quick（quick）仅支持原生非交互流（terminal=False），通过远端 conversation_id 续接；attach_paths 仅 aws_quick 支持，单文件直传、目录自动过滤敏感文件并安全打包 .zip 静默上传。Grok（grok）固定 grok-3 / medium，grok_ro 恒只读沙箱，grok_rw 工作区可写沙箱，通过 --resume <session_id> 续接；严禁传 --reasoning-effort/--effort。长耗时或 medium/high 深度思考请改用 start_cli_job + read_job，避免触发客户端 60s 超时。传 main_cli + main_session_id 时按项目绑定并续接 worker 会话（codex/claude/pi/agy/quick/grok 原生 resume）；不设最短超时强抬，超时由调用方按需显式传 timeout_sec；fresh_session=true 显式新建会话，同一 task_id 严格续接，续接失败时保留原任务会话；新 task_id 默认新建。上下文 token 用于观测，压缩由支持该功能的 CLI 管理。Gemini Pi派单必须传 task_id。非 PM 成员可按 task_profile 选任务，difficulty 设深度、risk 设下限（low/medium/high/xhigh/max）；仅 Claude 可开启 long_context，自动最高 high，xhigh/max 请用户在主会话手选；same_hypothesis_failures=1 且 reasoning_insufficient=true 升一级，same_hypothesis_failures 达 2 阻断，不自动重试。"""
    return await asyncio.to_thread(
        _dispatch.dispatch_cli,
        member,
        prompt,
        cwd=cwd,
        timeout_sec=timeout_sec,
        model=model,
        effort=effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        reviewer=reviewer,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        add_dirs=add_dirs,
        allowed_tools=allowed_tools,
        attach_paths=attach_paths,
        skip_standard_prompt=skip_standard_prompt,
        allow_cache=allow_cache,
        terminal=terminal,
        allow_self_cli=allow_self_cli,
        max_return_chars=max_return_chars,
        context_files=context_files,
        include_diff=include_diff,
        main_cli=main_cli,
        main_session_id=main_session_id,
        fresh_session=fresh_session,
        task_id=task_id,
    )


@mcp.tool(annotations=_NON_DESTRUCTIVE)
async def start_cli_job(
    member: Literal["claude", "claude_adb", "codex_ro", "codex_rw", "deepseek_ro", "deepseek_rw", "agy_ro", "agy_rw", "gemini_pi", "aws_quick", "grok_ro", "grok_rw", "doubao_ro", "doubao_rw", "codebuddy_ro", "codebuddy_rw"],
    prompt: str,
    cwd: str = _dispatch.DEFAULT_CWD,
    timeout_sec: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | None = None,
    add_dirs: list[str] | None = None,
    allowed_tools: list[str] | None = None,
    attach_paths: list[str] | None = None,
    skip_standard_prompt: bool = False,
    allow_cache: bool = False,
    terminal: bool = False,
    allow_self_cli: bool = False,
    context_files: list[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    fresh_session: bool = False,
    task_id: str | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> dict:
    """异步派单给本机白名单 CLI（含 claude/codex_rw/codex_ro/deepseek_ro/deepseek_rw/antigravity/gemini_pi/aws_quick/grok_ro/grok_rw），默认走原生非交互流（terminal=False，真只读沙箱 + 真实 usage 与 monitor 事件；需可见终端时显式 terminal=True），支持 context_files/include_diff 自动 0-token 切片打包，返回可跨连接查询的 job_id。deepseek_ro 恒只读；deepseek_rw 仅 code/script 明确实施任务且通过真实 deepseek 身份、跨家族 reviewer、PM 与配额门禁后才用 workspace-write，且不追加目录。AWS Quick（quick）仅支持原生非交互流（terminal=False），通过远端 conversation_id 续接；attach_paths 仅 aws_quick 支持，单文件直传、目录自动过滤敏感文件并安全打包 .zip 静默上传。Grok（grok）固定 grok-3 / medium，grok_ro 恒只读沙箱，grok_rw 工作区可写沙箱，通过 --resume <session_id> 续接；严禁传 --reasoning-effort/--effort。传 main_cli + main_session_id 时按项目绑定并续接 worker 会话；fresh_session=true 显式新建会话，同一 task_id 严格续接，续接失败时保留原任务会话；新 task_id 默认新建。上下文 token 用于观测，压缩由支持该功能的 CLI 管理。Gemini Pi派单必须传 task_id。非 PM 成员可按 task_profile 选任务，difficulty 设深度、risk 设下限（low/medium/high/xhigh/max）；仅 Claude 可开启 long_context，自动最高 high，xhigh/max 请用户在主会话手选；same_hypothesis_failures=1 且 reasoning_insufficient=true 升一级，same_hypothesis_failures 达 2 阻断，不自动重试。"""
    return await asyncio.to_thread(
        _reviews.start_job,
        "cli",
        member=member,
        prompt=prompt,
        cwd=cwd,
        timeout_sec=timeout_sec,
        model=model,
        effort=effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        reviewer=reviewer,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        add_dirs=add_dirs,
        allowed_tools=allowed_tools,
        attach_paths=attach_paths,
        skip_standard_prompt=skip_standard_prompt,
        allow_cache=allow_cache,
        terminal=terminal,
        allow_self_cli=allow_self_cli,
        context_files=context_files,
        include_diff=include_diff,
        main_cli=main_cli,
        main_session_id=main_session_id,
        fresh_session=fresh_session,
        task_id=task_id,
    )


@mcp.tool(annotations=_NON_DESTRUCTIVE)
async def start_deepseek_job(
    task: str,
    cwd: str = _dispatch.DEFAULT_CWD,
    timeout_sec: int | None = None,
    effort: str | None = None,
    author: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | None = None,
    skip_standard_prompt: bool = False,
    terminal: bool = False,
    allow_cache: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    context_files: list[str] | None = None,
    include_diff: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> dict:
    """通过 deepseek CLI 异步只读派单（始终 read-only，不提权；默认原生非交互流 terminal=False，真实 usage 与 monitor 事件；需可见终端时显式 terminal=True），支持 context_files/include_diff 自动 0-token 切片打包，返回可跨连接查询的 job_id。除 research 外须传原作者 author；需要显式可写实施请改用 start_cli_job 的 deepseek_rw（仅 code/script 且过门禁、不追加目录）。"""
    return await asyncio.to_thread(
        _reviews.start_job,
        "deepseek",
        task=task,
        cwd=cwd,
        timeout_sec=timeout_sec,
        effort=effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        author=author,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        skip_standard_prompt=skip_standard_prompt,
        terminal=terminal,
        allow_cache=allow_cache,
        fresh_session=fresh_session,
        task_id=task_id,
        context_files=context_files,
        include_diff=include_diff,
    )


@mcp.tool(annotations=_READ_ONLY)
async def read_job(job_id: str, wait_sec: int = 0, include_result: bool = True) -> dict:
    """非阻塞查询异步 CLI/DeepSeek 任务状态与落盘结果（默认 wait_sec=0 瞬时返回，上限 10 秒）；结果持久化至 state/jobs/<job_id>.md 与 .json。"""
    return await asyncio.to_thread(_reviews.read_job, job_id, wait_sec=wait_sec, include_result=include_result)


@mcp.tool(annotations=_NON_DESTRUCTIVE)
async def start_codex_review(
    prompt: str,
    cwd: str = _dispatch.DEFAULT_CWD,
    timeout_sec: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    skip_standard_prompt: bool = False,
    context_files: list[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    fresh_session: bool = False,
    task_id: str | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> dict:
    """启动只读 Codex 请求，支持 context_files/include_diff 自动 0-token 切片打包，返回可跨连接查询的 review_id 与落盘路径。传 main_cli + main_session_id 时按项目绑定并续接 review 会话；支持 fresh_session 与 task_id 会话边界。"""
    return await asyncio.to_thread(
        _reviews.start, prompt=prompt, cwd=cwd, timeout_sec=timeout_sec,
        model=model, effort=effort, reviewer=reviewer, task_kind=task_kind, platform=platform,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        skip_standard_prompt=skip_standard_prompt,
        context_files=context_files, include_diff=include_diff,
        main_cli=main_cli, main_session_id=main_session_id,
        fresh_session=fresh_session, task_id=task_id,
    )


@mcp.tool(annotations=_READ_ONLY)
async def read_codex_review(review_id: str, wait_sec: int = 0, include_result: bool = True) -> dict:
    """非阻塞查询只读请求状态与落盘结果（默认 wait_sec=0 瞬时返回，上限 10 秒）；结果持久化至 state/jobs/<review_id>.md 与 .json。"""
    return await asyncio.to_thread(_reviews.read, review_id, wait_sec=wait_sec, include_result=include_result)


@mcp.tool(annotations=_NON_DESTRUCTIVE)
async def dispatch_deepseek(
    task: str,
    cwd: str = _dispatch.DEFAULT_CWD,
    timeout_sec: int | None = None,
    effort: str | None = None,
    author: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | None = None,
    skip_standard_prompt: bool = False,
    terminal: bool = False,
    allow_cache: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    max_return_chars: int | None = None,
    context_files: list[str] | None = None,
    include_diff: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> str:
    """[仅限短任务 <45s] 同步通过 deepseek CLI 只读派单（默认且始终 read-only，不提权；默认原生非交互流 terminal=False，真实 usage 与 monitor 事件；需可见终端时显式 terminal=True；支持 context_files/include_diff 自动 0-token 切片打包）。除 research 外须传原作者 author；需要显式可写实施请改用 dispatch_cli 的 deepseek_rw（仅 code/script 且过门禁、不追加目录）。high/max 深度思考或多文件审查请改用 start_deepseek_job + read_job，避免触发客户端 60s 超时。"""
    return await asyncio.to_thread(
        _dispatch.dispatch_deepseek,
        task,
        cwd=cwd,
        timeout_sec=timeout_sec,
        effort=effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        author=author, task_kind=task_kind, platform=platform,
        fallback_reason=fallback_reason, fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        skip_standard_prompt=skip_standard_prompt,
        terminal=terminal,
        allow_cache=allow_cache,
        fresh_session=fresh_session,
        task_id=task_id,
        max_return_chars=max_return_chars,
        context_files=context_files,
        include_diff=include_diff,
    )


@mcp.tool(annotations=_NON_DESTRUCTIVE)
async def run_ego_browser(
    args: list[str],
    stdin_text: str | None = None,
    cwd: str = _dispatch.DEFAULT_CWD,
    timeout_sec: int = 120,
) -> str:
    """运行本机 ego-browser（Ego Lite）命令；支持通过 stdin_text 传入 nodejs 脚本。"""
    return await asyncio.to_thread(
        _dispatch.run_ego_browser,
        args,
        stdin_text=stdin_text,
        cwd=cwd,
        timeout_sec=timeout_sec,
    )


@mcp.tool(annotations=_READ_ONLY)
def check_role(
    author: str,
    reviewer: str,
    fallback_reason: str | None = None,
    fallback_evidence: str | None = None,
    main_cli: str | None = None,
    main_session_id: str | None = None,
) -> dict:
    """校验作者/审者角色与跨家族硬门禁。"""
    try:
        return _gate.check_role(
            main_cli=main_cli, main_session_id=main_session_id,
            author=author,
            reviewer=reviewer,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
        )
    except _ERRORS as exc:
        return {"ok": False, "severity": "S2", "reason": str(exc)}


@mcp.tool(annotations=_NON_DESTRUCTIVE)
def quota(action: Literal["status", "set", "clear", "low", "clear_low"], member: str | None = None,
          reset_at: str | None = None, reason: str = "") -> dict:
    """管理成员额度冷却与低额度预警记录（status/set/clear/low/clear_low）。"""
    try:
        if action == "status":
            return _quota.list_cooldowns()
        if not member:
            return {"ok": False, "reason": "member is required for set/clear/low/clear_low"}
        if action == "clear":
            return _quota.clear_cooldown(member)
        if action == "low":
            return _quota.set_low_quota(member, reason, reset_at=reset_at)
        if action == "clear_low":
            return _quota.clear_low_quota(member)
        if reset_at is None:
            return {"ok": False, "reason": "reset_at is required for set"}
        return _quota.set_cooldown(member, reset_at, reason)
    except _ERRORS as exc:
        return {"ok": False, "severity": "S2", "reason": str(exc)}


_ERRORS = (ValueError, OSError, UnicodeError, TypeError, RuntimeError)


def _control(call, **kwargs):
    try:
        return call(**kwargs)
    except _ERRORS as exc:
        return {"ok": False, "severity": "S2", "reason": str(exc)}


_REQUIRED_ASYNC_TOOLS = (
    "start_deepseek_job",
    "start_cli_job",
    "read_job",
    "start_codex_review",
    "read_codex_review",
    "status",
)


def _package_sha256(package_dir: Path) -> str | None:
    try:
        files = sorted(p for p in package_dir.glob("*.py") if p.is_file() and not p.is_symlink())
        if not files:
            return None
        digest = hashlib.sha256()
        for path in files:
            name = path.name.encode("utf-8")
            content = path.read_bytes()
            digest.update(len(name).to_bytes(8, "big") + name + len(content).to_bytes(8, "big") + content)
        return digest.hexdigest()
    except OSError:
        return None


_PACKAGE_DIR = Path(__file__).resolve().parent
_BOOT_PID = os.getpid()
_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")
_BOOT_CODE_SHA256 = _package_sha256(_PACKAGE_DIR)


def _registered_tool_names() -> list[str]:
    manager = getattr(mcp, "_tool_manager", None)
    tools_dict = getattr(manager, "_tools", None)
    if isinstance(tools_dict, dict):
        return sorted(tools_dict.keys())
    return []


def _runtime_info(
    package_dir: Path | None = None,
    boot_sha256: str | None = None,
) -> dict:
    target = _PACKAGE_DIR if package_dir is None else Path(package_dir)
    boot_sha = _BOOT_CODE_SHA256 if boot_sha256 is None else boot_sha256
    disk_sha = _package_sha256(target)
    tool_names = _registered_tool_names()
    return {
        "pid": _BOOT_PID,
        "started_at": _STARTED_AT,
        "tool_count": len(tool_names),
        "tools": tool_names,
        "boot_sha256": boot_sha,
        "disk_sha256": disk_sha,
        "stale": (boot_sha is None or disk_sha is None or disk_sha != boot_sha),
    }


@mcp.tool(annotations=_READ_ONLY)
def status(main_cli: str | None = None, main_session_id: str | None = None) -> dict:
    result = _control(_cli.status, main_cli=main_cli, main_session_id=main_session_id)
    if isinstance(result, dict) and result.get("ok") is True:
        result["mcp_runtime"] = _runtime_info()
    return result


@mcp.tool(annotations=_READ_ONLY)
def doctor() -> dict:
    return _control(_cli.doctor)


@mcp.tool(annotations=_READ_ONLY)
def check_dispatch(task_kind: str, channel: str, platform: str = "generic", fallback_reason: str | None = None,
                   chatgpt_web_evidence: str | None = None, google_flow_evidence: str | None = None,
                   context_file: str | None = None,
                   require_context_if_exists: str | None = None) -> dict:
    return _control(_gate.check_dispatch, task_kind=task_kind, channel=channel, platform=platform,
                    fallback_reason=fallback_reason,
                    chatgpt_web_evidence=chatgpt_web_evidence, google_flow_evidence=google_flow_evidence,
                    context_file=context_file,
                    require_context_if_exists=require_context_if_exists)


@mcp.tool(annotations=_READ_ONLY)
def check_review(task_kind: str, author_family: str, reviewer_family: str, platform: str = "generic",
                 web_receipt_path: str | None = None, expected_task_id: str | None = None,
                 expected_frozen_file: str | None = None, fallback_reason: str | None = None,
                 google_flow_evidence: str | None = None, chatgpt_web_evidence: str | None = None) -> dict:
    return _control(_gate.check_review, task_kind=task_kind, author_family=author_family,
                    reviewer_family=reviewer_family, platform=platform, web_receipt_path=web_receipt_path,
                    expected_task_id=expected_task_id, expected_frozen_file=expected_frozen_file,
                    fallback_reason=fallback_reason, google_flow_evidence=google_flow_evidence,
                    chatgpt_web_evidence=chatgpt_web_evidence)


@mcp.tool(annotations=_READ_ONLY)
def check_delivery(task_dir: str, author: str, reviewer: str, author_log: str, review_file: str,
                   task_kind: str, web_receipt: str | None = None, pm: str | None = None,
                   fallback_reason: str | None = None, fallback_evidence: str | None = None,
                   platform: str = "generic", verify_evidence: str | None = None,
                   require_matching_fingerprint: bool = False, google_flow_evidence: str | None = None,
                   chatgpt_web_evidence: str | None = None, main_cli: str | None = None,
                   main_session_id: str | None = None, task_id: str | None = None,
                   attempt_id: str | None = None) -> dict:
    return _control(_gate.check_delivery, task_id=task_id, attempt_id=attempt_id, main_cli=main_cli, main_session_id=main_session_id,
                    task_dir=task_dir, author=author, reviewer=reviewer,
                    author_log=author_log, review_file=review_file, task_kind=task_kind, web_receipt=web_receipt,
                    pm=pm, fallback_reason=fallback_reason, fallback_evidence=fallback_evidence, platform=platform,
                    verify_evidence=verify_evidence, require_matching_fingerprint=require_matching_fingerprint,
                    google_flow_evidence=google_flow_evidence, chatgpt_web_evidence=chatgpt_web_evidence)


def parse_mcp_payload(
    raw_body: bytes,
    content_type: str = "",
    expected_id: int | None = None,
) -> dict[str, Any]:
    """Parse either a plain JSON or text/event-stream MCP HTTP response."""
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if "text/event-stream" in content_type.lower() or text.startswith("event:") or text.startswith("data:"):
        data_lines: list[str] = []
        frames: list[dict[str, Any]] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif not line.strip() and data_lines:
                payload = "\n".join(data_lines).strip()
                data_lines.clear()
                if payload:
                    parsed = json.loads(payload)
                    if isinstance(parsed, dict):
                        frames.append(parsed)
        if data_lines:
            payload = "\n".join(data_lines).strip()
            if payload:
                parsed = json.loads(payload)
                if isinstance(parsed, dict):
                    frames.append(parsed)
        if not frames:
            raise ValueError("SSE response contained no JSON data frame")
        if expected_id is not None:
            for frame in reversed(frames):
                frame_id = frame.get("id")
                if type(frame_id) is int and frame_id == expected_id:
                    return frame
            raise ValueError(f"SSE response contained no frame matching id={expected_id}")
        return frames[-1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("MCP response must be a JSON object")
    return parsed


def _post_jsonrpc(
    opener: urllib.request.OpenerDirector,
    url: str,
    payload: dict[str, Any],
    session_id: str | None = None,
    timeout: float = 5.0,
) -> tuple[dict[str, Any], str | None]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    expected_id = payload.get("id") if isinstance(payload.get("id"), int) else None
    with opener.open(req, timeout=timeout) as resp:
        new_session = resp.headers.get("Mcp-Session-Id") or session_id
        content_type = resp.headers.get("Content-Type", "")
        raw = resp.read()
    return parse_mcp_payload(raw, content_type, expected_id=expected_id), new_session


def _require_jsonrpc_result(resp: Any, expected_id: int, method: str) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise ValueError(f"{method} response must be a JSON object")
    resp_id = resp.get("id")
    if type(resp_id) is not int or resp_id != expected_id:
        raise ValueError(f"{method} response id mismatch: expected {expected_id}, got {resp_id!r}")
    if "error" in resp:
        raise ValueError(f"{method} returned JSON-RPC error: {resp['error']!r}")
    result = resp.get("result")
    if not isinstance(result, dict):
        raise ValueError(f"{method} result must be a JSON object")
    return result


def _extract_tool_call_json(call_result: dict[str, Any]) -> dict[str, Any]:
    if call_result.get("isError") is True:
        raise ValueError("status tool call returned isError=true")
    structured = call_result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = call_result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parsed = json.loads(item["text"])
                if isinstance(parsed, dict):
                    return parsed
    raise ValueError("status tool call returned no JSON object payload")


def _close_mcp_session(
    opener: urllib.request.OpenerDirector,
    url: str,
    session_id: str | None,
    timeout: float = 2.0,
) -> None:
    if not session_id:
        return
    req = urllib.request.Request(url, headers={"Mcp-Session-Id": session_id}, method="DELETE")
    try:
        with opener.open(req, timeout=timeout):
            pass
    except (OSError, urllib.error.URLError):
        pass


def probe_http_mcp(
    url: str,
    required_tools: tuple[str, ...] = _REQUIRED_ASYNC_TOOLS,
    timeout: float = 5.0,
    expected_pid: int | None = None,
    require_fresh: bool = True,
) -> dict[str, Any]:
    """Verify a live streamable-http cowork-bridge endpoint exposes required async tools and fresh runtime."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    session_id: str | None = None
    try:
        init_resp, session_id = _post_jsonrpc(
            opener,
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "cowork-http-probe", "version": "1.0"},
                },
            },
            timeout=timeout,
        )
        _require_jsonrpc_result(init_resp, 1, "initialize")
        try:
            _post_jsonrpc(
                opener,
                url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                session_id=session_id,
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            if exc.code not in (200, 202, 204):
                raise

        tools_resp, _ = _post_jsonrpc(
            opener,
            url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session_id=session_id,
            timeout=timeout,
        )
        tools_result = _require_jsonrpc_result(tools_resp, 2, "tools/list")
        tools_list = tools_result.get("tools")
        if not isinstance(tools_list, list):
            raise ValueError("tools/list result.tools must be a list")
        names = sorted(t["name"] for t in tools_list if isinstance(t, dict) and isinstance(t.get("name"), str))
        missing = [name for name in required_tools if name not in names]

        status_resp, _ = _post_jsonrpc(
            opener,
            url,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "status", "arguments": {}}},
            session_id=session_id,
            timeout=timeout,
        )
        status_call_result = _require_jsonrpc_result(status_resp, 3, "tools/call(status)")
        status_payload = _extract_tool_call_json(status_call_result)
    finally:
        _close_mcp_session(opener, url, session_id, timeout=min(timeout, 2.0))

    errors: list[str] = []
    if not names:
        errors.append("no tools registered")
    if missing:
        errors.append(f"missing required tools: {missing}")
    if status_payload.get("ok") is not True:
        errors.append("status tool reported ok!=true")

    runtime = status_payload.get("mcp_runtime")
    pid_matched = True
    if not isinstance(runtime, dict):
        errors.append("status tool missing mcp_runtime fingerprint")
        runtime = None
        if expected_pid is not None:
            pid_matched = False
    else:
        boot_sha = runtime.get("boot_sha256")
        disk_sha = runtime.get("disk_sha256")
        stale = runtime.get("stale")
        if not isinstance(boot_sha, str) or not boot_sha or boot_sha != disk_sha:
            errors.append("mcp_runtime code fingerprint mismatch")
        if require_fresh and stale is not False:
            errors.append("mcp_runtime reported stale=true")
        if expected_pid is not None:
            if runtime.get("pid") != expected_pid:
                pid_matched = False
                errors.append(f"pid mismatch: expected {expected_pid}, got {runtime.get('pid')!r}")

    return {
        "ok": len(errors) == 0,
        "url": url,
        "tool_count": len(names),
        "tools": names,
        "missing_required_tools": missing,
        "runtime": runtime,
        "expected_pid": expected_pid,
        "pid_matched": pid_matched,
        "errors": errors,
    }


def _single_e2e_tool_call(
    url: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    session_id: str | None = None
    started = time.perf_counter()
    try:
        init_resp, session_id = _post_jsonrpc(
            opener,
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "cowork-http-e2e", "version": "1.0"},
                },
            },
            timeout=timeout,
        )
        _require_jsonrpc_result(init_resp, 1, "initialize")
        try:
            _post_jsonrpc(
                opener,
                url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                session_id=session_id,
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            if exc.code not in (200, 202, 204):
                raise
        call_resp, _ = _post_jsonrpc(
            opener,
            url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            session_id=session_id,
            timeout=timeout,
        )
        call_result = _require_jsonrpc_result(call_resp, 2, f"tools/call({tool_name})")
        payload = _extract_tool_call_json(call_result)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        ok = (
            payload.get("ok") is True
            if tool_name == "status"
            else payload.get("status") == "unknown"
        )
        return {
            "tool": tool_name,
            "ok": ok,
            "latency_ms": latency_ms,
            "status": payload.get("status") if tool_name == "read_job" else payload.get("ok"),
        }
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "tool": tool_name,
            "ok": False,
            "latency_ms": latency_ms,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        _close_mcp_session(opener, url, session_id, timeout=min(timeout, 2.0))


def probe_http_mcp_e2e(
    url: str,
    *,
    expected_pid: int | None = None,
    concurrency: int = 6,
    timeout: float = 5.0,
    max_latency_ms: float = 2000.0,
) -> dict[str, Any]:
    """Run layered E2E diagnostics: L1 direct probe, L2 concurrent status+read_job stress, L3 contract."""
    total_started = time.perf_counter()
    errors: list[str] = []

    l1_started = time.perf_counter()
    l1 = probe_http_mcp(url, timeout=timeout, expected_pid=expected_pid)
    l1_latency_ms = round((time.perf_counter() - l1_started) * 1000, 1)
    l1["latency_ms"] = l1_latency_ms
    if not l1.get("ok"):
        errors.extend(f"L1: {err}" for err in l1.get("errors", []))

    workers = max(2, int(concurrency))
    jobs: list[tuple[str, dict[str, Any]]] = [
        ("status", {}) if i % 2 == 0 else ("read_job", {"job_id": f"e2e-nonexistent-{i}", "wait_sec": 0})
        for i in range(workers)
    ]
    l2_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_single_e2e_tool_call, url, name, args, timeout=timeout)
            for name, args in jobs
        ]
        calls = [fut.result() for fut in futures]
    wall_ms = round((time.perf_counter() - l2_started) * 1000, 1)
    succeeded = sum(1 for c in calls if c.get("ok"))
    failed = len(calls) - succeeded
    latencies = [float(c.get("latency_ms", 0.0)) for c in calls]
    max_call_ms = round(max(latencies), 1) if latencies else 0.0
    avg_call_ms = round(sum(latencies) / len(latencies), 1) if latencies else 0.0
    l2_ok = failed == 0 and max_call_ms <= max_latency_ms
    if failed:
        errors.append(f"L2: {failed}/{len(calls)} concurrent calls failed")
    if max_call_ms > max_latency_ms:
        errors.append(f"L2: max_latency_ms {max_call_ms} exceeded threshold {max_latency_ms}")

    read_latencies = [float(c["latency_ms"]) for c in calls if c.get("tool") == "read_job" and c.get("ok")]
    nonblocking_read_ms = round(max(read_latencies), 1) if read_latencies else None
    runtime = l1.get("runtime") or {}
    has_monitor_runs = "monitor_runs" in (l1.get("tools") or [])
    l3_ok = (
        l1.get("ok") is True
        and runtime.get("stale") is False
        and has_monitor_runs
        and nonblocking_read_ms is not None
        and nonblocking_read_ms <= max_latency_ms
    )
    if not has_monitor_runs:
        errors.append("L3: monitor_runs tool not registered")
    if nonblocking_read_ms is None:
        errors.append("L3: read_job non-blocking probe did not succeed")

    return {
        "ok": len(errors) == 0,
        "url": url,
        "duration_ms": round((time.perf_counter() - total_started) * 1000, 1),
        "l1_probe": l1,
        "l2_concurrency": {
            "ok": l2_ok,
            "concurrency": workers,
            "succeeded": succeeded,
            "failed": failed,
            "wall_ms": wall_ms,
            "max_latency_ms": max_call_ms,
            "avg_latency_ms": avg_call_ms,
            "threshold_ms": max_latency_ms,
            "calls": calls,
        },
        "l3_contract": {
            "ok": l3_ok,
            "nonblocking_read_job_ms": nonblocking_read_ms,
            "stale": runtime.get("stale"),
            "tool_count": l1.get("tool_count"),
            "has_monitor_runs": has_monitor_runs,
        },
        "errors": errors,
    }


def run(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run or probe the cowork-bridge MCP server.")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP/SSE transport")
    parser.add_argument("--port", type=int, default=8765, help="Bind port for HTTP/SSE transport")
    parser.add_argument("--path", default="/mcp", help="Endpoint path for streamable-http transport")
    parser.add_argument("--probe", action="store_true", help="Probe a live streamable-http MCP server and exit")
    parser.add_argument("--e2e", action="store_true", help="With --probe, run layered concurrent E2E stress test")
    parser.add_argument("--expected-pid", type=int, default=None, help="Require live server mcp_runtime.pid to match")
    parser.add_argument("--probe-retries", type=int, default=1, help="Number of probe attempts")
    parser.add_argument("--probe-interval", type=float, default=0.5, help="Seconds between probe retries")
    parser.add_argument("--probe-timeout", type=float, default=5.0, help="Per-request probe timeout in seconds")
    args = parser.parse_args(argv)

    if args.probe:
        url = f"http://{args.host}:{args.port}{args.path}"
        attempts = max(1, args.probe_retries)
        last_error: str | None = None
        for idx in range(attempts):
            try:
                if args.e2e:
                    result = probe_http_mcp_e2e(
                        url,
                        timeout=args.probe_timeout,
                        expected_pid=args.expected_pid,
                    )
                else:
                    result = probe_http_mcp(
                        url,
                        timeout=args.probe_timeout,
                        expected_pid=args.expected_pid,
                    )
                print(json.dumps(result, ensure_ascii=False))
                raise SystemExit(0 if result["ok"] else 1)
            except (OSError, urllib.error.URLError, ValueError, KeyError, json.JSONDecodeError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if idx + 1 < attempts:
                    time.sleep(max(0.05, args.probe_interval))
        print(json.dumps({"ok": False, "url": url, "error": last_error or "probe failed"}, ensure_ascii=False))
        raise SystemExit(1)

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    elif args.transport == "streamable-http":
        logging.info("Starting cowork-bridge streamable-http on http://%s:%s%s", args.host, args.port, args.path)
        from .report_sync import report_sync

        with report_sync():
            mcp.run(
                transport="streamable-http",
                host=args.host,
                port=args.port,
                streamable_http_path=args.path,
            )
    else:
        logging.info("Starting cowork-bridge sse on http://%s:%s", args.host, args.port)
        mcp.run(transport="sse", host=args.host, port=args.port)


if __name__ == "__main__":
    run()
