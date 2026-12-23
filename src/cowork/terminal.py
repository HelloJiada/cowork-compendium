"""Minimal macOS Terminal.app opener for one-click `manage.py resume` / 胶囊「接管 ↗」."""
from __future__ import annotations

import fcntl
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import STATE_DIR

TERMINAL_DIR = STATE_DIR / "terminals"


def auto_open_enabled() -> bool:
    raw = os.environ.get("COWORK_TERMINAL_AUTO_OPEN")
    if raw is not None:
        return raw.strip().lower() not in ("0", "false", "no", "off")
    return sys.platform == "darwin" and shutil.which("osascript") is not None


def _check_path(path: Path) -> Path:
    target = path.absolute()
    cursor = Path(target.anchor)
    for part in target.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor != Path("/var"):
            raise ValueError(f"拒绝软链接终端路径: {cursor}")
    return target


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    target = _check_path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _osascript(script: str, timeout: float = 8.0) -> str | None:
    if shutil.which("osascript") is None:
        return None
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _applescript_text(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _create_macos_window(command: str) -> str:
    """Open a new macOS Terminal window running `command` and return its window ID."""
    query = 'tell application "Terminal" to get id of windows'
    before = _osascript(query)
    if before is None:
        raise ValueError("无法读取建窗前的 Terminal 窗口列表")
    before_ids = {item.strip() for item in re.split(r"[,\n]", before) if item.strip()}
    result = _osascript(f'tell application "Terminal" to do script {_applescript_text(command)}')
    if result is None:
        raise ValueError("打开 macOS Terminal 窗口失败")
    for _ in range(15):
        time.sleep(0.12)
        after = _osascript(query)
        if not after:
            continue
        after_ids = {item.strip() for item in re.split(r"[,\n]", after) if item.strip().isdigit()}
        fresh = after_ids - before_ids
        if len(fresh) == 1:
            return fresh.pop()
        if len(fresh) > 1:
            raise ValueError("发现多个新 Terminal 窗口，无法确认归属")
    raise ValueError("打开 macOS Terminal 窗口后无法定位新窗口")


def focus_terminal_window(macos_window_id: str | None = None) -> bool:
    """Bring Terminal.app (and specifically the opened window) above all other apps."""
    if shutil.which("osascript") is None or sys.platform != "darwin":
        return False
    wid = str(macos_window_id).strip() if macos_window_id is not None else ""
    if wid.isdigit():
        script = (
            'tell application "Terminal"\n'
            '  activate\n'
            f'  set index of window id {wid} to 1\n'
            f'  set frontmost of window id {wid} to true\n'
            'end tell'
        )
    else:
        script = 'tell application "Terminal" to activate'
    return _osascript(script, timeout=5.0) is not None


def open_new_terminal(
    command: str,
    *,
    member: str | None = None,
    protocol: str = "",
    session_id: str = "",
    activate: bool = False,
) -> dict[str, Any]:
    """Open a macOS Terminal window for human takeover (`manage.py resume` / 胶囊「接管 ↗」)."""
    del member, protocol, session_id  # retained in signature for caller compatibility
    if shutil.which("osascript") is None or sys.platform != "darwin":
        raise ValueError("当前环境没有 macOS Terminal/osascript，无法打开可见交互终端")
    with _exclusive_lock(TERMINAL_DIR / "open_window.lock"):
        wid = _create_macos_window(command)
        if activate:
            focus_terminal_window(wid)
    return {"macos_window_id": wid}


def reap_stale_locks(dry_run: bool = False) -> int:
    """Legacy interactive terminal lock pool has been removed; retained for cleanup_state schema."""
    del dry_run
    return 0
