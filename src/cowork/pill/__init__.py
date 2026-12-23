"""macOS native top floating pill lifecycle package for Co-Work."""

from .manager import (
    DEFAULT_SERVER_URL,
    binary_path,
    build_pill,
    hash_path,
    lock_path,
    log_path,
    pid_path,
    pill_status,
    restart_pill,
    source_path,
    source_sha256,
    start_pill,
    stop_pill,
)

__all__ = [
    "DEFAULT_SERVER_URL",
    "binary_path",
    "build_pill",
    "hash_path",
    "lock_path",
    "log_path",
    "pid_path",
    "pill_status",
    "restart_pill",
    "source_path",
    "source_sha256",
    "start_pill",
    "stop_pill",
]
