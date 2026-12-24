"""Lifecycle manager for the native macOS Co-Work top pill.

The pill is a tiny AppKit client compiled with the system ``swiftc`` into
``state/bin/cowork-pill``.  This module manages its source fingerprint,
atomic builds, process identity checks, start/stop lifecycle, and explicit
opt-in macOS login autostart (``pill autostart --enable/--disable``).
Start/stop/build never implicitly install launch agents.
"""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import math
import os
import plistlib
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..config import ROOT, STATE_DIR

DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
SOURCE_REL = Path("src") / "cowork" / "pill" / "CoWorkPill.swift"
BUILD_TIMEOUT_SEC = 180.0
START_TIMEOUT_SEC = 5.0
STOP_TIMEOUT_SEC = 5.0
_LOG_TAIL_LINES = 12
_MEMBER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _ensure_absolute(path: Path) -> Path:
    path = Path(path).expanduser()
    return path if path.is_absolute() else path.absolute()


def _check_path(path: Path) -> Path:
    """Reject any symlink component (except macOS' /var and /tmp roots)."""
    path = _ensure_absolute(path)
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor not in (Path("/var"), Path("/tmp")):
            raise ValueError(f"拒绝软链接胶囊路径: {cursor}")
    return path


def source_path() -> Path:
    return _check_path(Path(ROOT) / SOURCE_REL)


def binary_path() -> Path:
    return _check_path(Path(STATE_DIR) / "bin" / "cowork-pill")


def hash_path() -> Path:
    return _check_path(Path(STATE_DIR) / "bin" / "cowork-pill.sha256")


def pid_path() -> Path:
    return _check_path(Path(STATE_DIR) / "bin" / "cowork-pill.pid")


def log_path() -> Path:
    return _check_path(Path(STATE_DIR) / "monitor" / "pill.log")


def lock_path() -> Path:
    return _check_path(Path(STATE_DIR) / "bin" / "cowork-pill.lock")


_LOCK_LOCAL = threading.local()


@contextmanager
def _pill_lock() -> Iterator[None]:
    depth = getattr(_LOCK_LOCAL, "depth", 0)
    if depth > 0:
        _LOCK_LOCAL.depth = depth + 1
        try:
            yield
        finally:
            _LOCK_LOCAL.depth = depth
        return
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    _check_path(path.parent)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    locked = False
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        locked = True
        _LOCK_LOCAL.depth = 1
        try:
            yield
        finally:
            _LOCK_LOCAL.depth = 0
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_sha256() -> str:
    source = source_path()
    if not source.is_file():
        raise FileNotFoundError(f"缺失胶囊 Swift 源码: {source}")
    return _file_sha256(source)


def _read_sha_file(path: Path) -> str | None:
    path = _check_path(path)
    if not path.is_file():
        return None
    try:
        value = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        return None
    return value


def _write_sha_file(path: Path, digest: str) -> None:
    path = _check_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _check_path(path.parent)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        temp.write_text(digest + "\n", encoding="ascii")
        os.replace(temp, path)
    finally:
        try:
            if temp.exists() or temp.is_symlink():
                temp.unlink()
        except OSError:
            pass


def _swiftc_binary() -> str:
    return shutil.which("swiftc") or "/usr/bin/swiftc"


def build_pill(force: bool = False) -> dict[str, Any]:
    with _pill_lock():
        return _build_pill_unlocked(force)


def _build_pill_unlocked(force: bool = False) -> dict[str, Any]:
    """Compile the Swift pill atomically when its source SHA256 changed."""
    source = source_path()
    binary = binary_path()
    hash_file = hash_path()
    if not source.is_file():
        raise FileNotFoundError(f"缺失胶囊 Swift 源码: {source}")
    digest = source_sha256()
    binary_exists = binary.is_file() and not binary.is_symlink()
    stored = _read_sha_file(hash_file)
    if (
        not force
        and binary_exists
        and os.access(binary, os.X_OK)
        and stored == digest
    ):
        return {
            "ok": True,
            "built": False,
            "rebuilt": False,
            "up_to_date": True,
            "source_sha256": digest,
            "binary": str(binary),
            "binary_sha256": _file_sha256(binary),
            "hash_path": str(hash_file),
        }

    swiftc = _swiftc_binary()
    bin_dir = _check_path(binary.parent)
    bin_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    _check_path(bin_dir)
    module_cache = _check_path(Path(STATE_DIR) / "cache" / "swift-module-cache")
    module_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_path(module_cache)
    temp_binary = _check_path(
        bin_dir / f".{binary.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    )
    command = [
        swiftc,
        "-module-cache-path",
        str(module_cache),
        "-parse-as-library",
        "-O",
        "-warnings-as-errors",
        "-swift-version",
        "6",
        "-framework",
        "AppKit",
        "-framework",
        "SwiftUI",
        "-o",
        str(temp_binary),
        str(source),
    ]
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=BUILD_TIMEOUT_SEC,
        )
        if process.returncode != 0:
            message = (process.stderr or process.stdout or "").strip()
            if len(message) > 1200:
                message = message[-1200:]
            return {
                "ok": False,
                "built": False,
                "rebuilt": False,
                "up_to_date": False,
                "source_sha256": digest,
                "binary": str(binary),
                "command": command,
                "reason": f"swiftc 编译失败（exit={process.returncode}）"
                + (f": {message}" if message else ""),
            }
        if not temp_binary.is_file() or temp_binary.is_symlink():
            return {
                "ok": False,
                "built": False,
                "rebuilt": False,
                "up_to_date": False,
                "source_sha256": digest,
                "binary": str(binary),
                "command": command,
                "reason": "swiftc 未生成胶囊二进制",
            }
        os.chmod(temp_binary, 0o755)
        os.replace(temp_binary, binary)
        _write_sha_file(hash_file, digest)
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "built": False,
            "rebuilt": False,
            "up_to_date": False,
            "source_sha256": digest,
            "binary": str(binary),
            "command": command,
            "reason": f"swiftc 执行失败: {exc}",
        }
    finally:
        try:
            if temp_binary.exists() or temp_binary.is_symlink():
                temp_binary.unlink()
        except OSError:
            pass
    return {
        "ok": True,
        "built": True,
        "rebuilt": True,
        "up_to_date": False,
        "source_sha256": digest,
        "binary": str(binary),
        "binary_sha256": _file_sha256(binary),
        "hash_path": str(hash_file),
        "command": command,
    }


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if shutil.which("ps"):
        try:
            proc = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip().startswith("Z"):
                return False
        except (OSError, subprocess.SubprocessError):
            pass
    return True


def _process_command(pid: int) -> str:
    if not isinstance(pid, int) or pid <= 0:
        return ""
    try:
        proc = subprocess.run(
            ["ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _command_tokens(command: str) -> list[str]:
    if not command.strip():
        return []
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _is_pill_command(command: str) -> bool:
    text = command.strip()
    if not text:
        return False
    try:
        expected = str(binary_path())
    except ValueError:
        return False
    if text == expected:
        return True
    return text.startswith(expected + " ") or text.startswith(expected + "\t")


def _proc_pidpath(pid: int) -> str | None:
    if sys.platform != "darwin":
        return None
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        proc_pidpath = libproc.proc_pidpath
        proc_pidpath.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        proc_pidpath.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(4096)
        length = proc_pidpath(
            pid,
            ctypes.cast(buffer, ctypes.c_void_p),
            ctypes.c_uint32(len(buffer)),
        )
        if length <= 0:
            return None
        raw = buffer.value
        if isinstance(raw, bytes):
            return raw.decode("utf-8", "surrogateescape")
    except Exception:
        return None
    return None


def _is_pill_process(pid: int, command: str | None = None) -> bool:
    if not _pid_alive(pid):
        return False
    try:
        expected = str(binary_path().resolve())
    except (OSError, ValueError):
        expected = ""
    if expected:
        real = _proc_pidpath(pid)
        if real:
            try:
                real_path = str(Path(real).resolve())
            except OSError:
                real_path = real
            return real_path == expected or os.path.realpath(real) == os.path.realpath(expected)
    resolved = _process_command(pid) if command is None else command
    return _is_pill_command(resolved)


def _server_url_from_command(command: str | None) -> str | None:
    tokens = _command_tokens(command or "")
    for index, token in enumerate(tokens):
        if token == "--server-url" and index + 1 < len(tokens):
            value = tokens[index + 1].strip()
            return value or None
        if token.startswith("--server-url="):
            value = token.split("=", 1)[1].strip()
            return value or None
    return None


def _inspect_pid_file(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "pid": None,
        "alive": False,
        "is_pill": False,
        "command": None,
        "present": False,
        "valid": False,
    }
    path = _check_path(path)
    if not path.exists():
        return info
    info["present"] = True
    if not path.is_file():
        return info
    try:
        raw = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return info
    if not raw.isdecimal():
        return info
    pid = int(raw)
    if pid <= 0:
        return info
    info["pid"] = pid
    info["valid"] = True
    info["alive"] = _pid_alive(pid)
    if info["alive"]:
        command = _process_command(pid)
        info["command"] = command
        info["is_pill"] = _is_pill_process(pid, command=command)
    return info


def _safe_unlink(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _tail_log(path: Path, lines: int = _LOG_TAIL_LINES) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def _normalize_server_url(raw: str | None) -> str:
    if raw is None:
        return DEFAULT_SERVER_URL
    if not isinstance(raw, str):
        raise ValueError("server_url 必须是字符串")
    value = raw.strip()
    if not value:
        return DEFAULT_SERVER_URL
    while value.endswith("/") and len(value) > 1:
        value = value[:-1]
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("server_url 必须是 http(s)://host[:port] 形式")
    host = parsed.hostname.lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("server_url 仅支持本机地址（127.0.0.1 / localhost / [::1]）")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("server_url 不允许携带用户信息")
    if parsed.query or parsed.fragment:
        raise ValueError("server_url 不允许携带查询串或片段")
    if parsed.path not in ("", "/"):
        raise ValueError("server_url 不允许携带路径")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("server_url 端口无效") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("server_url 端口超出范围")
    netloc = host if not (port is not None) else f"{host}:{port}"
    if host == "::1":
        netloc = f"[::1]" if port is None else f"[::1]:{port}"
    return f"{parsed.scheme}://{netloc}"


def _canonical_member_id(raw: str) -> str:
    if raw in ("agy_ro", "agy_rw", "agy_worker", "agy_cli"):
        return "agy_worker"
    for suffix in ("_ro", "_rw"):
        if raw.endswith(suffix):
            return raw[: -len(suffix)]
    return raw


def _validated_member_id(raw: object, flag: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{flag} 必须是成员标识字符串")
    value = raw.strip()
    if not _MEMBER_ID_PATTERN.fullmatch(value):
        raise ValueError(f"{flag} 成员标识无效: {raw!r}")
    canonical = _canonical_member_id(value)
    try:
        from ..config import load_team
        team = load_team()
    except (OSError, ValueError, TypeError):
        return canonical
    members = team.get("members") if isinstance(team, dict) else None
    if isinstance(members, dict) and members:
        allowed: set[str] = set(members)
        for entry in members.values():
            aliases = entry.get("aliases") if isinstance(entry, dict) else None
            if isinstance(aliases, list):
                allowed.update(alias for alias in aliases if isinstance(alias, str))
        if canonical not in allowed:
            raise ValueError(f"{flag} 成员不在团队名单中: {raw!r}")
    return canonical


def _validated_demo_bot(raw: object, flag: str = "--demo-bot") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{flag} 必须是成员标识字符串")
    value = raw.strip()
    if not _MEMBER_ID_PATTERN.fullmatch(value):
        raise ValueError(f"{flag} 成员标识无效: {raw!r}")
    try:
        from ..config import load_team, resolve_member_id
        team = load_team()
    except Exception as exc:
        raise ValueError(f"{flag} 无法读取团队成员配置: {exc}") from exc
    if not isinstance(team, dict):
        raise ValueError(f"{flag} 团队成员配置无效")
    members = team.get("members")
    if not isinstance(members, dict) or not members:
        raise ValueError(f"{flag} 团队成员配置为空")
    core_members = {
        "antigravity", "agy_worker", "codex", "deepseek", "gemini_pi", "aws_quick", "grok", "doubao", "codebuddy", "claude",
    }
    valid_core_members = [
        member_id
        for member_id in core_members
        if isinstance(members.get(member_id), dict)
        and (
            isinstance(members[member_id].get("cli"), dict)
            or (member_id == "antigravity" and not isinstance(members[member_id].get("web"), dict))
        )
    ]
    if not valid_core_members:
        raise ValueError(f"{flag} 核心成员配置无效")
    if value == "all":
        return "all"
    try:
        canonical = resolve_member_id(value, team)
    except (ValueError, TypeError, KeyError):
        canonical = _canonical_member_id(value)
    entry = members.get(canonical)
    if (
        canonical not in core_members
        or not isinstance(entry, dict)
        or (
            not isinstance(entry.get("cli"), dict)
            and not (canonical == "antigravity" and not isinstance(entry.get("web"), dict))
        )
    ):
        raise ValueError(f"{flag} 仅支持核心 CLI 成员或 all: {raw!r}")
    return canonical


def _validated_edge(raw: object, flag: str = "--edge") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{flag} 必须是 top/left/right 字符串")
    value = raw.strip()
    if value not in ("top", "left", "right"):
        raise ValueError(f"{flag} 仅支持 top/left/right: {raw!r}")
    return value


def _normalized_offset(raw: object) -> float:
    if isinstance(raw, bool):
        raise ValueError("--offset 必须是有限数值（像素）")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("--offset 不能为空")
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError(f"--offset 必须是有限数值（像素）: {raw!r}") from exc
    else:
        raise ValueError("--offset 必须是有限数值（像素）")
    if not math.isfinite(value) or abs(value) > 100000:
        raise ValueError("--offset 必须是有限数值（像素，绝对值 <= 100000）")
    return value


def _format_offset_arg(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


def _normalize_pill_options(
    selected_member: object = None,
    offset: object = None,
    demo_fly: object = None,
    demo_bubble: object = None,
    demo_bot: object = None,
) -> tuple[str | None, float | None, str | None, str | None]:
    member = (
        _validated_member_id(selected_member, "--select-member")
        if selected_member is not None else None
    )
    normalized_offset = _normalized_offset(offset) if offset is not None else None
    demo = _validated_member_id(demo_fly, "--demo-fly") if demo_fly is not None else None
    bubble = (
        _validated_member_id(demo_bubble, "--demo-bubble")
        if demo_bubble is not None else None
    )
    if demo_bot is not None:
        _validated_demo_bot(demo_bot)
    return member, normalized_offset, demo, bubble


def pill_status() -> dict[str, Any]:
    """Return binary freshness and verified running state without side effects."""
    source = source_path()
    binary = binary_path()
    hash_file = hash_path()
    pid_file = pid_path()
    log_file = log_path()

    source_digest: str | None = None
    source_error: str | None = None
    try:
        source_digest = source_sha256()
    except (OSError, ValueError) as exc:
        source_error = str(exc)

    binary_exists = binary.is_file() and not binary.is_symlink()
    binary_executable = binary_exists and os.access(binary, os.X_OK)
    stored_digest = _read_sha_file(hash_file) if hash_file.exists() or hash_file.is_symlink() else None
    stale = (
        source_digest is None
        or not binary_executable
        or stored_digest != source_digest
    )
    pid_info = _inspect_pid_file(pid_file)
    running = bool(pid_info["alive"] and pid_info["is_pill"])
    running_pid = pid_info["pid"] if running else None
    server_url = DEFAULT_SERVER_URL
    if running:
        server_url = _server_url_from_command(pid_info.get("command")) or DEFAULT_SERVER_URL

    result: dict[str, Any] = {
        "ok": source_error is None,
        "running": running,
        "pid": running_pid,
        "binary": str(binary),
        "binary_exists": binary_exists,
        "stale": stale,
        "source_sha256": source_digest,
        "stored_sha256": stored_digest,
        "hash_path": str(hash_file),
        "pid_file": str(pid_file),
        "pid_file_present": bool(pid_info["present"]),
        "pid_identity_ok": running,
        "log_path": str(log_file),
        "server_url": server_url,
    }
    if source_error:
        result["reason"] = source_error
    if binary_exists:
        try:
            result["binary_sha256"] = _file_sha256(binary)
        except OSError:
            result["binary_sha256"] = None
    return result


def _clean_stale_pid_file(pid_file: Path) -> bool:
    pid_file = _check_path(pid_file)
    if pid_file.exists() or pid_file.is_symlink():
        return _safe_unlink(pid_file)
    return False


def _wait_for_started(proc: Any, pid_file: Path, log_file: Path) -> dict[str, Any]:
    deadline = time.monotonic() + START_TIMEOUT_SEC
    expected_pid = str(proc.pid)
    while time.monotonic() < deadline:
        returncode = proc.poll()
        if returncode is not None:
            tail = _tail_log(log_file)
            return {
                "ok": False,
                "running": False,
                "started": False,
                "reused": False,
                "reason": f"胶囊启动后立即退出（exit={returncode}）"
                + (f": {tail}" if tail else ""),
            }
        try:
            raw_pid = pid_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            raw_pid = ""
        if raw_pid == expected_pid:
            return {
                "ok": True,
                "running": True,
                "started": True,
                "reused": False,
                "pid": proc.pid,
            }
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
    tail = _tail_log(log_file)
    return {
        "ok": False,
        "running": False,
        "started": False,
        "reused": False,
        "reason": "胶囊启动超时：未写入 PID 文件"
        + (f": {tail}" if tail else ""),
    }


def _prepare_start_locked(
    server_url: str,
    force_rebuild: bool,
    initially_expanded: bool,
    selected_member: str | None = None,
    offset: float | None = None,
    demo_fly: str | None = None,
    demo_bubble: str | None = None,
    demo_bot: str | None = None,
    edge: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Do all pre-launch work while the caller holds the pill lock."""
    url = _normalize_server_url(server_url)
    binary = binary_path()
    pid_file = pid_path()
    log_file = log_path()

    status = pill_status()
    if status.get("running"):
        return ({
            "ok": True,
            "running": True,
            "started": False,
            "reused": True,
            "pid": status.get("pid"),
            "server_url": status.get("server_url") or url,
            "binary": str(binary),
            "pid_file": str(pid_file),
            "log_path": str(log_file),
            "stale": status.get("stale", False),
        }, None)

    _clean_stale_pid_file(pid_file)
    build = build_pill(force=force_rebuild)
    if not build.get("ok"):
        return ({
            "ok": False,
            "running": False,
            "started": False,
            "reused": False,
            "reason": build.get("reason", "胶囊构建失败"),
            "build": build,
            "binary": str(binary),
            "server_url": url,
        }, None)

    args = [
        str(binary),
        "--server-url",
        url,
        "--pid-file",
        str(pid_file),
    ]
    if initially_expanded:
        args.append("--expanded")
    if selected_member is not None:
        args.extend(["--select-member", selected_member])
    if offset is not None:
        args.extend(["--offset", _format_offset_arg(offset)])
    if edge is not None:
        args.extend(["--edge", edge])
    if demo_fly is not None:
        args.extend(["--demo-fly", demo_fly])
    if demo_bubble is not None:
        args.extend(["--demo-bubble", demo_bubble])
    if demo_bot is not None:
        args.extend(["--demo-bot", demo_bot])
    return None, {
        "args": args,
        "binary": str(binary),
        "server_url": url,
        "pid_file": pid_file,
        "log_file": log_file,
        "build": build,
    }


def _spawn_foreground_locked(
    plan: dict[str, Any],
) -> tuple[dict[str, Any] | None, Any | None]:
    """Spawn the foreground child while holding the pill lock and confirm its PID."""
    args = plan["args"]
    binary = plan["binary"]
    url = plan["server_url"]
    pid_file = plan["pid_file"]
    log_file = plan["log_file"]
    build = plan["build"]
    try:
        proc = subprocess.Popen(args)
    except (OSError, subprocess.SubprocessError) as exc:
        return ({
            "ok": False,
            "running": False,
            "started": False,
            "reused": False,
            "foreground": True,
            "reason": f"胶囊前台启动失败: {exc}",
            "binary": binary,
            "server_url": url,
            "pid_file": str(pid_file),
            "build": build,
        }, None)
    state = _wait_for_started(proc, pid_file, log_file)
    if not state.get("ok"):
        _clean_stale_pid_file(pid_file)
        state.update({
            "foreground": True,
            "binary": binary,
            "server_url": url,
            "pid_file": str(pid_file),
            "log_path": str(log_file),
            "build": build,
        })
        return (state, None)
    return (None, proc)


def _wait_foreground_exit(proc: Any, plan: dict[str, Any]) -> dict[str, Any]:
    """Wait for the foreground child outside the lock to keep ``pill stop`` deadlock-free."""
    binary = plan["binary"]
    url = plan["server_url"]
    pid_file = str(plan["pid_file"])
    log_file = str(plan["log_file"])
    build = plan["build"]
    try:
        returncode = proc.wait()
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "running": False,
            "started": True,
            "reused": False,
            "foreground": True,
            "reason": f"胶囊前台等待失败: {exc}",
            "binary": binary,
            "server_url": url,
            "pid_file": pid_file,
            "log_path": log_file,
            "build": build,
        }
    result: dict[str, Any] = {
        "ok": returncode == 0,
        "running": False,
        "started": True,
        "reused": False,
        "foreground": True,
        "returncode": returncode,
        "binary": binary,
        "server_url": url,
        "pid_file": pid_file,
        "log_path": log_file,
        "build": build,
    }
    if returncode != 0:
        result["reason"] = f"胶囊前台退出（exit={returncode}）"
    return result


def _validated_start_options(
    server_url: str,
    *,
    selected_member: str | None = None,
    offset: float | str | None = None,
    demo_fly: str | None = None,
    demo_bubble: str | None = None,
    demo_bot: str | None = None,
    edge: str | None = None,
) -> tuple[str, dict[str, Any]]:
    selected_member, norm_offset, demo_fly, demo_bubble = _normalize_pill_options(
        selected_member=selected_member,
        offset=offset,
        demo_fly=demo_fly,
        demo_bubble=demo_bubble,
    )
    demo_bot_value = _validated_demo_bot(demo_bot) if demo_bot is not None else None
    edge_value = _validated_edge(edge) if edge is not None else None
    url = _normalize_server_url(server_url)
    opts = {
        "selected_member": selected_member,
        "offset": norm_offset,
        "demo_fly": demo_fly,
        "demo_bubble": demo_bubble,
        "demo_bot": demo_bot_value,
        "edge": edge_value,
    }
    return url, opts


def start_pill(
    server_url: str = DEFAULT_SERVER_URL,
    force_rebuild: bool = False,
    foreground: bool = False,
    initially_expanded: bool = False,
    selected_member: str | None = None,
    offset: float | str | None = None,
    demo_fly: str | None = None,
    demo_bubble: str | None = None,
    demo_bot: str | None = None,
    edge: str | None = None,
) -> dict[str, Any]:
    url, opts = _validated_start_options(
        server_url,
        selected_member=selected_member,
        offset=offset,
        demo_fly=demo_fly,
        demo_bubble=demo_bubble,
        demo_bot=demo_bot,
        edge=edge,
    )
    if foreground:
        with _pill_lock():
            result, plan = _prepare_start_locked(
                server_url=url,
                force_rebuild=force_rebuild,
                initially_expanded=initially_expanded,
                **opts,
            )
            if plan is None:
                assert result is not None
                return result
            failure, proc = _spawn_foreground_locked(plan)
            if failure is not None:
                return failure
        assert proc is not None
        return _wait_foreground_exit(proc, plan)
    with _pill_lock():
        return _start_pill_unlocked(
            server_url=url,
            force_rebuild=force_rebuild,
            initially_expanded=initially_expanded,
            **opts,
        )


def _start_pill_unlocked(
    server_url: str = DEFAULT_SERVER_URL,
    force_rebuild: bool = False,
    initially_expanded: bool = False,
    selected_member: str | None = None,
    offset: float | None = None,
    demo_fly: str | None = None,
    demo_bubble: str | None = None,
    demo_bot: str | None = None,
    edge: str | None = None,
) -> dict[str, Any]:
    """Start the pill idempotently; background launch is detached and logged."""
    result, plan = _prepare_start_locked(
        server_url=server_url,
        force_rebuild=force_rebuild,
        initially_expanded=initially_expanded,
        selected_member=selected_member,
        offset=offset,
        demo_fly=demo_fly,
        demo_bubble=demo_bubble,
        demo_bot=demo_bot,
        edge=edge,
    )
    if result is not None:
        return result
    assert plan is not None
    args = plan["args"]
    binary = plan["binary"]
    url = plan["server_url"]
    pid_file = plan["pid_file"]
    log_file = plan["log_file"]
    build = plan["build"]

    log_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_path(log_file.parent)
    try:
        log_stream = log_file.open("a", encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "running": False,
            "started": False,
            "reused": False,
            "reason": f"无法打开胶囊日志: {exc}",
            "binary": str(binary),
            "log_path": str(log_file),
            "server_url": url,
            "build": build,
        }
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "running": False,
            "started": False,
            "reused": False,
            "reason": f"胶囊后台启动失败: {exc}",
            "binary": str(binary),
            "log_path": str(log_file),
            "server_url": url,
            "build": build,
        }
    finally:
        log_stream.close()

    state = _wait_for_started(proc, pid_file, log_file)
    if not state.get("ok"):
        state.update({
            "binary": str(binary),
            "log_path": str(log_file),
            "server_url": url,
            "build": build,
        })
        return state
    return {
        **state,
        "server_url": url,
        "binary": str(binary),
        "pid_file": str(pid_file),
        "log_path": str(log_file),
        "build": build,
    }


def stop_pill(timeout_sec: float = STOP_TIMEOUT_SEC) -> dict[str, Any]:
    """Gracefully stop the verified pill process; never signal unrelated PIDs."""
    if (
        isinstance(timeout_sec, bool)
        or not isinstance(timeout_sec, (int, float))
        or timeout_sec < 0
    ):
        raise ValueError("timeout_sec 必须为非负数")
    with _pill_lock():
        return _stop_pill_unlocked(timeout_sec)


def _stop_pill_unlocked(timeout_sec: float = STOP_TIMEOUT_SEC) -> dict[str, Any]:
    pid_file = pid_path()
    info = _inspect_pid_file(pid_file)
    if info["pid"] is None:
        cleaned = _safe_unlink(pid_file) if info["present"] else False
        return {
            "ok": True,
            "stopped": False,
            "running": False,
            "pid": None,
            "forced": False,
            "already_stopped": True,
            "cleaned_stale_pid_file": cleaned,
        }
    pid = int(info["pid"])
    if not info["alive"]:
        _safe_unlink(pid_file)
        return {
            "ok": True,
            "stopped": False,
            "running": False,
            "pid": pid,
            "forced": False,
            "already_stopped": True,
            "cleaned_stale_pid_file": True,
        }
    if not info["is_pill"]:
        _safe_unlink(pid_file)
        return {
            "ok": False,
            "stopped": False,
            "running": False,
            "pid": pid,
            "forced": False,
            "refused": True,
            "cleaned_stale_pid_file": True,
            "reason": f"PID {pid} 不是 cowork-pill 进程，拒绝终止；已清理陈旧 PID 文件",
        }
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _safe_unlink(pid_file)
        return {
            "ok": True,
            "stopped": False,
            "running": False,
            "pid": pid,
            "forced": False,
            "already_stopped": True,
        }
    except OSError as exc:
        return {
            "ok": False,
            "stopped": False,
            "running": True,
            "pid": pid,
            "forced": False,
            "reason": f"发送 SIGTERM 失败: {exc}",
        }

    deadline = time.monotonic() + float(timeout_sec)
    exited = False
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            exited = True
            break
        time.sleep(0.05)
    if not exited and not _pid_alive(pid):
        exited = True
    forced = False
    if not exited:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            exited = True
        except OSError as exc:
            return {
                "ok": False,
                "stopped": False,
                "running": True,
                "pid": pid,
                "forced": False,
                "reason": f"发送 SIGKILL 失败: {exc}",
            }
        else:
            forced = True
            kill_deadline = time.monotonic() + 1.0
            while time.monotonic() < kill_deadline:
                if not _pid_alive(pid):
                    exited = True
                    break
                time.sleep(0.02)
            if _pid_alive(pid):
                return {
                    "ok": False,
                    "stopped": False,
                    "running": True,
                    "pid": pid,
                    "forced": forced,
                    "reason": f"无法终止 cowork-pill 进程 PID {pid}",
                }
            exited = True
    _safe_unlink(pid_file)
    return {
        "ok": True,
        "stopped": exited,
        "running": False,
        "pid": pid,
        "forced": forced,
        "already_stopped": False,
    }


def restart_pill(
    server_url: str = DEFAULT_SERVER_URL,
    force_rebuild: bool = False,
    foreground: bool = False,
    initially_expanded: bool = False,
    selected_member: str | None = None,
    offset: float | str | None = None,
    demo_fly: str | None = None,
    demo_bubble: str | None = None,
    demo_bot: str | None = None,
    edge: str | None = None,
) -> dict[str, Any]:
    url, opts = _validated_start_options(
        server_url,
        selected_member=selected_member,
        offset=offset,
        demo_fly=demo_fly,
        demo_bubble=demo_bubble,
        demo_bot=demo_bot,
        edge=edge,
    )
    if foreground:
        with _pill_lock():
            stop_result = stop_pill()
            if not stop_result.get("ok"):
                return {
                    "ok": False,
                    "restarted": False,
                    "stop": stop_result,
                    "reason": stop_result.get("reason", "停止旧胶囊失败"),
                }
            start_result, plan = _prepare_start_locked(
                server_url=url,
                force_rebuild=force_rebuild,
                initially_expanded=initially_expanded,
                **opts,
            )
            if plan is None:
                assert start_result is not None
                return {**start_result, "restarted": bool(start_result.get("ok")), "stop": stop_result}
            failure, proc = _spawn_foreground_locked(plan)
            if failure is not None:
                return {**failure, "restarted": False, "stop": stop_result}
        assert proc is not None
        start_result = _wait_foreground_exit(proc, plan)
        return {**start_result, "restarted": bool(start_result.get("ok")), "stop": stop_result}
    with _pill_lock():
        stop_result = stop_pill()
        if not stop_result.get("ok"):
            return {
                "ok": False,
                "restarted": False,
                "stop": stop_result,
                "reason": stop_result.get("reason", "停止旧胶囊失败"),
            }
        start_kwargs: dict[str, Any] = {
            "server_url": url,
            "force_rebuild": force_rebuild,
            "foreground": False,
            "initially_expanded": initially_expanded,
            **{k: v for k, v in opts.items() if v is not None},
        }
        start_result = start_pill(**start_kwargs)
        return {**start_result, "restarted": bool(start_result.get("ok")), "stop": stop_result}


AUTOSTART_LABEL = "com.cowork.cowork.pill"


def autostart_plist_path(launch_agents_dir: Path | None = None) -> Path:
    base = (
        _ensure_absolute(launch_agents_dir)
        if launch_agents_dir is not None
        else Path.home() / "Library" / "LaunchAgents"
    )
    return _check_path(base / f"{AUTOSTART_LABEL}.plist")


def autostart_status(*, launch_agents_dir: Path | None = None) -> dict[str, Any]:
    plist_file = autostart_plist_path(launch_agents_dir)
    if not plist_file.is_file():
        return {
            "ok": True,
            "enabled": False,
            "label": AUTOSTART_LABEL,
            "plist": str(plist_file),
        }
    parsed: dict[str, Any] = {}
    try:
        with plist_file.open("rb") as fh:
            loaded = plistlib.load(fh)
        if isinstance(loaded, dict):
            parsed = loaded
    except Exception:
        parsed = {}
    return {
        "ok": True,
        "enabled": True,
        "label": str(parsed.get("Label") or AUTOSTART_LABEL),
        "plist": str(plist_file),
        "run_at_load": bool(parsed.get("RunAtLoad")),
        "keep_alive": bool(parsed.get("KeepAlive")),
        "program_arguments": list(parsed.get("ProgramArguments") or []),
    }


def _launchctl_domain() -> str:
    return f"gui/{os.getuid()}"


def install_autostart(
    *,
    server_url: str = DEFAULT_SERVER_URL,
    edge: str = "top",
    launch_agents_dir: Path | None = None,
    register_launchctl: bool = True,
) -> dict[str, Any]:
    url = _normalize_server_url(server_url)
    edge_value = _validated_edge(edge)
    plist_file = autostart_plist_path(launch_agents_dir)
    plist_file.parent.mkdir(parents=True, exist_ok=True)
    autostart_log = _check_path(Path(STATE_DIR) / "monitor" / "pill_autostart.log")
    autostart_log.parent.mkdir(parents=True, exist_ok=True)
    manage_py = _check_path(Path(ROOT) / "manage.py")
    payload = {
        "Label": AUTOSTART_LABEL,
        "ProgramArguments": [
            sys.executable,
            "-B",
            str(manage_py),
            "pill",
            "start",
            "--server-url",
            url,
            "--edge",
            edge_value,
        ],
        "WorkingDirectory": str(Path(ROOT)),
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(autostart_log),
        "StandardErrorPath": str(autostart_log),
    }
    raw = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    tmp_file = plist_file.with_suffix(".plist.tmp")
    tmp_file.write_bytes(raw)
    os.chmod(tmp_file, 0o644)
    os.replace(tmp_file, plist_file)
    bootstrapped = False
    if register_launchctl and sys.platform == "darwin" and shutil.which("launchctl"):
        domain = _launchctl_domain()
        subprocess.run(
            ["launchctl", "bootout", domain, str(plist_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        proc = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        bootstrapped = proc.returncode == 0
    return {
        "ok": True,
        "enabled": True,
        "label": AUTOSTART_LABEL,
        "plist": str(plist_file),
        "server_url": url,
        "edge": edge_value,
        "bootstrapped": bootstrapped,
    }


def uninstall_autostart(
    *,
    launch_agents_dir: Path | None = None,
    register_launchctl: bool = True,
) -> dict[str, Any]:
    plist_file = autostart_plist_path(launch_agents_dir)
    existed = plist_file.is_file()
    if existed and register_launchctl and sys.platform == "darwin" and shutil.which("launchctl"):
        subprocess.run(
            ["launchctl", "bootout", _launchctl_domain(), str(plist_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    _safe_unlink(plist_file)
    return {
        "ok": True,
        "enabled": False,
        "removed": existed,
        "label": AUTOSTART_LABEL,
        "plist": str(plist_file),
    }
