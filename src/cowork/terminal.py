"""Optional tmux-backed real-terminal execution for dispatches."""

from __future__ import annotations

import ctypes
import ctypes.util
import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from .config import STATE_DIR

logger = logging.getLogger("cowork.terminal")

DEFAULT_SESSION = "cowork"
TERMINAL_DIR = STATE_DIR / "terminal"
TERMINALS_FILE = STATE_DIR / "terminals" / "terminals.json"
AUTO_OPEN = True
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TERMINAL_ID_RE = re.compile(r"^[A-Za-z0-9:._@-]{1,120}$")


def tmux_available() -> bool:
    return shutil.which("tmux") is not None


def session_name(explicit: str | None = None) -> str:
    override = os.environ.get("COWORK_TMUX_SESSION")
    value = explicit or (override.strip() if override else "") or DEFAULT_SESSION
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", value):
        raise ValueError(f"无效的 tmux 会话名: {value!r}")
    return value


def clean_output(raw: str) -> str:
    text = _ANSI_RE.sub("", raw)
    return text.replace("\r\n", "\n").replace("\r", "")


def auto_open_enabled() -> bool:
    raw = os.environ.get("COWORK_TERMINAL_AUTO_OPEN")
    if raw is not None:
        return raw.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(AUTO_OPEN) and sys.platform == "darwin" and shutil.which("osascript") is not None


def _check_path(path: Path) -> Path:
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor not in (Path("/var"), Path("/tmp")):
            raise ValueError(f"拒绝软链接终端路径: {cursor}")
    return path


@contextmanager
def _terminals_lock() -> Iterator[Path]:
    path = _check_path(Path(TERMINALS_FILE))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(path.with_suffix(path.suffix + ".lock"))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield path
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_terminals(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {}
    rows = data.get("terminals") if isinstance(data, dict) else None
    return {k: v for k, v in rows.items() if isinstance(v, dict)} if isinstance(rows, dict) else {}


def _write_terminals(path: Path, rows: dict[str, dict[str, Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"terminals": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def list_terminals() -> list[dict[str, Any]]:
    with _terminals_lock() as path:
        rows = _read_terminals(path)
    return sorted(rows.values(), key=lambda row: str(row.get("locked_at") or ""))


def acquire_terminal_lock(
    terminal_id: str,
    *,
    member: str,
    session: str,
    window_id: str,
    window_name: str,
    attempt: str | None = None,
    pane_id: str | None = None,
    raw_log: str | None = None,
    macos_window_id: str | None = None,
    tty: str | None = None,
    term_session_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(terminal_id, str) or not _TERMINAL_ID_RE.match(terminal_id):
        raise ValueError(f"无效的终端 ID: {terminal_id!r}")
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with _terminals_lock() as path:
        rows = _read_terminals(path)
        existing = rows.get(terminal_id)
        if isinstance(existing, dict) and existing.get("status") == "locked":
            raise ValueError(
                f"终端已被锁定: {terminal_id}（成员 {existing.get('member')} / {existing.get('attempt')}）"
            )
        entry = {
            "terminal_id": terminal_id,
            "member": member,
            "session": session,
            "window_id": window_id,
            "window_name": window_name,
            "pane_id": pane_id,
            "attempt": attempt,
            "raw_log": raw_log,
            "macos_window_id": macos_window_id,
            "tty": tty,
            "term_session_id": term_session_id,
            "status": "locked",
            "locked_at": now,
            "released_at": None,
        }
        rows[terminal_id] = entry
        _write_terminals(path, rows)
    return entry


def update_terminal_lock(terminal_id: str, **fields: Any) -> None:
    with _terminals_lock() as path:
        rows = _read_terminals(path)
        entry = rows.get(terminal_id)
        if not isinstance(entry, dict):
            return
        entry.update(fields)
        _write_terminals(path, rows)


def release_terminal_lock(terminal_id: str) -> None:
    with _terminals_lock() as path:
        rows = _read_terminals(path)
        entry = rows.get(terminal_id)
        if not isinstance(entry, dict):
            return
        entry["status"] = "released"
        entry["released_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        _write_terminals(path, rows)


def prune_terminals(max_age_days: int | None = None) -> int:
    if max_age_days is None:
        raw = os.environ.get("COWORK_TERMINAL_TTL_DAYS", "30")
        try:
            max_age_days = int(raw.strip())
        except ValueError:
            max_age_days = 30
    if max_age_days is None or max_age_days <= 0:
        return 0
    cutoff = time.time() - max_age_days * 86400
    with _terminals_lock() as path:
        rows = _read_terminals(path)
        kept: dict[str, dict[str, Any]] = {}
        for key, row in rows.items():
            if row.get("status") == "locked":
                kept[key] = row
                continue
            stamp = row.get("locked_at") or row.get("released_at")
            try:
                parsed = time.mktime(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, TypeError):
                kept[key] = row
                continue
            if parsed >= cutoff:
                kept[key] = row
        removed = len(rows) - len(kept)
        if removed:
            _write_terminals(path, kept)
    return removed


def _tmux(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    binary = shutil.which("tmux")
    if not binary:
        raise ValueError("未找到 tmux，无法启用真终端派单模式")
    proc = subprocess.run([binary, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(f"tmux {' '.join(args[:2])} 失败: {detail}")
    return proc


def _window_target(session: str, window_id: str) -> str:
    return f"{session}:{window_id}"


def _osascript(script: str, timeout: float = 8.0) -> str | None:
    if shutil.which("osascript") is None:
        return None
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _term_session_id_for_tty(tty: str | None) -> str | None:
    if not tty:
        return None
    dev = tty.removeprefix("/dev/")
    try:
        ps = subprocess.run(["ps", "-ax", "-o", "tty=,pid="], capture_output=True, text=True)
    except OSError:
        return None
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"))
    except OSError:
        return None
    for line in ps.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] != dev:
            continue
        try:
            pid = int(parts[1])
            mib = (ctypes.c_int * 3)(1, 49, pid)
            size = ctypes.c_size_t(0)
            if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
                continue
            buf = ctypes.create_string_buffer(size.value)
            if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
                continue
            for item in buf.raw[4:].split(b"\0"):
                if item.startswith(b"TERM_SESSION_ID="):
                    return item.split(b"=", 1)[1].decode(errors="replace")
        except Exception:
            continue
    return None


def open_visible_terminal(session: str, window_id: str) -> dict[str, Any]:
    """Open a new macOS Terminal window attached to the tmux session dispatch window."""
    if not auto_open_enabled():
        return {}
    before = _osascript('tell application "Terminal" to get id of windows')
    before_ids = {item.strip() for item in re.split(r"[,\n]", before or "") if item.strip()}
    _tmux("select-window", "-t", f"{session}:{window_id}", check=False)
    _osascript(f'tell application "Terminal" to do script "tmux attach -t {session}"')
    macos_window_id = None
    for _ in range(12):
        time.sleep(0.15)
        after = _osascript('tell application "Terminal" to get id of windows')
        after_ids = [item.strip() for item in re.split(r"[,\n]", after or "") if item.strip()]
        fresh = [item for item in after_ids if item not in before_ids]
        if fresh:
            macos_window_id = fresh[-1]
            break
    _tmux("select-window", "-t", f"{session}:{window_id}", check=False)
    if macos_window_id is None:
        logger.warning("terminal auto-open did not find a new Terminal window session=%s window=%s", session, window_id)
        return {}
    tty = _osascript(
        f'tell application "Terminal" to get tty of selected tab of window id {macos_window_id}'
    ) or None
    term_session_id = _term_session_id_for_tty(tty)
    logger.info(
        "terminal visible opened macos_window_id=%s tty=%s term_session_id=%s session=%s window=%s",
        macos_window_id, tty, term_session_id, session, window_id,
    )
    return {"macos_window_id": macos_window_id, "tty": tty, "term_session_id": term_session_id}


def _applescript_text(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _applescript_expr(text: str) -> str:
    normalized = str(text).replace("\r\n", "\n").replace("\r", "\n")
    sections: list[str] = []
    for line_index, line in enumerate(normalized.split("\n")):
        if line_index:
            sections.append("(ASCII character 10)")
        for tab_index, chunk in enumerate(line.split("\t")):
            if tab_index:
                sections.append("(ASCII character 9)")
            if chunk:
                escaped = chunk.replace("\\", "\\\\").replace('"', '\\"')
                sections.append('"' + escaped + '"')
    return " & ".join(sections) if sections else '""'


def open_new_terminal(command: str) -> dict[str, Any]:
    """Open a new macOS Terminal window running `command` in a real shell/TUI."""
    if shutil.which("osascript") is None or sys.platform != "darwin":
        raise ValueError("当前环境没有 macOS Terminal/osascript，无法打开可见交互终端")
    before = _osascript('tell application "Terminal" to get id of windows')
    before_ids = {item.strip() for item in re.split(r"[,\n]", before or "") if item.strip()}
    result = _osascript(f'tell application "Terminal" to do script {_applescript_text(command)}')
    if result is None:
        raise ValueError("打开 macOS Terminal 窗口失败")
    macos_window_id = None
    for _ in range(15):
        time.sleep(0.12)
        after = _osascript('tell application "Terminal" to get id of windows')
        after_ids = [item.strip() for item in re.split(r"[,\n]", after or "") if item.strip()]
        fresh = [item for item in after_ids if item not in before_ids]
        if fresh:
            macos_window_id = fresh[-1]
            break
    if macos_window_id is None:
        raise ValueError("打开 macOS Terminal 窗口后无法定位新窗口")
    tty = _osascript(
        f'tell application "Terminal" to get tty of selected tab of window id {macos_window_id}'
    ) or None
    term_session_id = None
    for _ in range(10):
        term_session_id = _term_session_id_for_tty(tty)
        if term_session_id:
            break
        time.sleep(0.15)
    logger.info(
        "terminal interactive opened macos_window_id=%s tty=%s term_session_id=%s",
        macos_window_id, tty, term_session_id,
    )
    return {"macos_window_id": macos_window_id, "tty": tty, "term_session_id": term_session_id}


def send_terminal_input(macos_window_id: str, text: str) -> None:
    if not isinstance(macos_window_id, str) or not macos_window_id.strip():
        raise ValueError("缺少 macOS Terminal window id")
    command = f'tell application "Terminal" to do script {_applescript_text(text)} in (selected tab of window id {macos_window_id})'
    if "\n" in str(text) or "\r" in str(text):
        command = (
            "set esc to (ASCII character 27)\n"
            f"set body to {_applescript_expr(str(text))}\n"
            "tell application \"Terminal\"\n"
            "  do script (esc & \"[200~\" & body & esc & \"[201~\") "
            f"in (selected tab of window id {macos_window_id})\n"
            "end tell"
        )
    if _osascript(command) is None:
        raise ValueError(f"向 Terminal 窗口 {macos_window_id} 发送输入失败")


def submit_terminal_input(macos_window_id: str) -> None:
    """Send a single clean Return to the target pane via pty without stealing focus."""
    script = (
        f'tell application "Terminal" to do script "" '
        f'in (selected tab of window id {macos_window_id})'
    )
    if _osascript(script, timeout=5.0) is None:
        raise ValueError(f"向 Terminal 窗口 {macos_window_id} 发送回车失败")


def close_terminal_window(macos_window_id: str, tty: str | None = None) -> None:
    """Terminate processes on the target tty and close its macOS Terminal window."""
    if not isinstance(macos_window_id, str) or not macos_window_id.strip():
        return
    if isinstance(tty, str) and tty.strip():
        dev = tty.removeprefix("/dev/")
        try:
            ps = subprocess.run(["ps", "-ax", "-o", "tty=,pid="], capture_output=True, text=True)
            pids = []
            for line in ps.stdout.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] == dev and parts[1].isdigit():
                    pids.append(int(parts[1]))
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            if pids:
                time.sleep(0.3)
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        except OSError:
            pass
    _osascript(f'tell application "Terminal" to close window id {macos_window_id}', timeout=5.0)


def read_terminal_contents(macos_window_id: str) -> str:
    return _osascript(
        f'tell application "Terminal" to get contents of selected tab of window id {macos_window_id}',
        timeout=4.0,
    ) or ""


def window_exists(macos_window_id: str) -> bool:
    if not isinstance(macos_window_id, str) or not macos_window_id.strip():
        return False
    result = _osascript(f'tell application "Terminal" to get id of window id {macos_window_id}', timeout=4.0)
    return bool(result)


def wait_pi_session_file(session_id: str, *, timeout: float = 10.0, root: Path | None = None) -> Path | None:
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", session_id):
        return None
    base = Path(root) if root is not None else Path.home() / ".pi" / "agent" / "sessions"
    pattern = f"*_{session_id}.jsonl"
    deadline = time.monotonic() + timeout
    while True:
        try:
            matches = sorted(base.glob(f"*/{pattern}"), key=lambda p: p.stat().st_mtime, reverse=True)
            if matches:
                return matches[0]
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.15)


def _build_run_script(
    directory: Path,
    command: Sequence[str],
    *,
    cwd: str,
    env: dict[str, str] | None,
    stdin_text: str | None,
) -> tuple[Path, Path, Path, Path]:
    start_file = directory / "start"
    rc_file = directory / "rc"
    raw_log = directory / "raw.log"
    script = directory / "run.sh"
    lines = ["#!/bin/bash", "set +e"]
    for key, value in sorted((env or {}).items()):
        if not _ENV_KEY_RE.match(key) or not isinstance(value, str):
            continue
        lines.append(f"export {key}={shlex.quote(value)}")
    lines.append(f"cd -- {shlex.quote(cwd)} || {{ printf '127\\n' > {shlex.quote(str(rc_file))}; exit 127; }}")
    lines.append(f"while [ ! -f {shlex.quote(str(start_file))} ]; do sleep 0.02; done")
    stdin_path = "/dev/null"
    if stdin_text is not None:
        stdin_file = directory / "stdin.txt"
        stdin_file.write_text(stdin_text, encoding="utf-8")
        os.chmod(stdin_file, 0o600)
        stdin_path = str(stdin_file)
    lines.append(f"{shlex.join([str(part) for part in command])} < {shlex.quote(stdin_path)}")
    lines.append("rc=$?")
    lines.append(f"printf '%s\\n' \"$rc\" > {shlex.quote(str(rc_file))}")
    lines.append("exit \"$rc\"")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(script, 0o700)
    return script, start_file, rc_file, raw_log


def _create_window(tmux_session: str, window_name: str, script: Path) -> tuple[str, str]:
    exists = _tmux("has-session", "-t", f"={tmux_session}", check=False).returncode == 0
    if exists:
        created = _tmux(
            "new-window", "-d", "-P", "-F", "#{window_id} #{pane_id}", "-t", f"={tmux_session}",
            "-n", window_name, "/bin/bash", str(script),
        )
    else:
        created = _tmux(
            "new-session", "-d", "-P", "-F", "#{window_id} #{pane_id}",
            "-s", tmux_session, "-n", window_name, "/bin/bash", str(script),
        )
    parts = created.stdout.strip().splitlines()[0].split()
    return parts[0], parts[1]


def run_command(
    command: Sequence[str],
    *,
    cwd: str,
    env: dict[str, str] | None,
    timeout_sec: int | None,
    label: str = "worker",
    stdin_text: str | None = None,
    session: str | None = None,
) -> subprocess.CompletedProcess:
    """Run command in a visible, locked, interactive tmux window with captured output."""
    if not tmux_available():
        raise ValueError("未找到 tmux，无法启用真终端派单模式")
    if not command:
        raise ValueError("terminal 模式需要非空 command")
    tmux_session = session_name(session)
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", str(label)).strip("-")[:28] or "worker"
    short_id = uuid.uuid4().hex[:8]
    attempt_dir = Path(TERMINAL_DIR) / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_label}-{short_id}"
    attempt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    script, start_file, rc_file, raw_log = _build_run_script(
        attempt_dir, command, cwd=cwd, env=env, stdin_text=stdin_text
    )
    window_name = f"{safe_label}-{short_id}"
    window_id, worker_pane = _create_window(tmux_session, window_name, script)
    target = _window_target(tmux_session, window_id)
    terminal_id = f"tmux:{tmux_session}:{window_id}"
    meta: dict[str, Any] = {
        "session": tmux_session,
        "window_id": window_id,
        "window_name": window_name,
        "target": target,
        "worker_pane": worker_pane,
        "terminal_id": terminal_id,
        "label": label,
        "cwd": cwd,
        "script": str(script),
        "raw_log": str(raw_log),
        "rc_file": str(rc_file),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "attach": f"tmux attach -t {tmux_session}",
        "status": "preparing",
    }
    locked = False
    try:
        acquire_terminal_lock(
            terminal_id,
            member=str(label),
            session=tmux_session,
            window_id=window_id,
            window_name=window_name,
            attempt=attempt_dir.name,
            pane_id=worker_pane,
            raw_log=str(raw_log),
        )
        locked = True
        _tmux("set-option", "-w", "-t", target, "remain-on-exit", "on")
        _tmux("set-option", "-w", "-t", target, "history-limit", "100000", check=False)
        pipe_cmd = f"exec cat >> {shlex.quote(str(raw_log))}"
        _tmux("pipe-pane", "-o", "-t", worker_pane, pipe_cmd)
        shell_pane = None
        try:
            created_shell = _tmux(
                "split-window", "-v", "-P", "-F", "#{pane_id}", "-t", worker_pane,
                "-l", "8", "-c", cwd, "/bin/bash", "-i",
            )
            shell_pane = created_shell.stdout.strip().splitlines()[0]
            meta["shell_pane"] = shell_pane
            update_terminal_lock(terminal_id, shell_pane=shell_pane)
            _tmux("select-pane", "-t", shell_pane, check=False)
        except ValueError as exc:
            logger.warning("terminal interactive shell pane failed: %s", exc)
        auto_meta: dict[str, Any] = {}
        if auto_open_enabled():
            try:
                auto_meta = open_visible_terminal(tmux_session, window_id)
            except Exception as exc:
                logger.warning("terminal auto-open failed: %s", exc)
                auto_meta = {}
        if auto_meta:
            meta.update(auto_meta)
            update_terminal_lock(terminal_id, **auto_meta)
        meta["status"] = "locked"
        (attempt_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        start_file.write_text("start\n", encoding="utf-8")
        deadline = time.monotonic() + timeout_sec if timeout_sec is not None else None
        while not rc_file.is_file():
            if deadline is not None and time.monotonic() >= deadline:
                _tmux("kill-window", "-t", target, check=False)
                partial = ""
                try:
                    partial = clean_output(raw_log.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
                raise subprocess.TimeoutExpired(
                    str(command), timeout_sec, output=partial, stderr=partial
                )
            time.sleep(0.05)
        flush_deadline = time.monotonic() + 2.0
        while time.monotonic() < flush_deadline:
            pane = _tmux("list-panes", "-t", worker_pane, "-F", "#{pane_dead}", check=False)
            if pane.returncode != 0 or pane.stdout.strip().startswith("1"):
                break
            time.sleep(0.03)
        time.sleep(0.05)
        try:
            raw = raw_log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        try:
            returncode = int(rc_file.read_text(encoding="utf-8").strip() or "1")
        except (OSError, ValueError):
            returncode = 1
        return subprocess.CompletedProcess(
            args=list(command),
            returncode=returncode,
            stdout=clean_output(raw),
            stderr="",
        )
    finally:
        if locked:
            meta["status"] = "released"
            meta["released_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            try:
                release_terminal_lock(terminal_id)
            except Exception as exc:
                logger.warning("terminal lock release failed: %s", exc)
        try:
            (attempt_dir / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
