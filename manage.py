#!/usr/bin/env python3
"""Compatibility entry point delegating to src/cowork/cli.py."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _maybe_reexec_venv(argv: list[str] | None) -> None:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args or args[0] not in ("check", "doctor"):
        return
    if os.environ.get("COWORK_NO_REEXEC") == "1":
        return
    venv_python = ROOT / "tools" / ".venv" / "bin" / "python"
    if venv_python.is_file() and os.access(venv_python, os.X_OK):
        if Path(sys.prefix).resolve() != venv_python.parent.parent.resolve():
            os.environ["COWORK_NO_REEXEC"] = "1"
            os.execv(str(venv_python), [str(venv_python), "-B", str(Path(__file__).resolve()), *args])


_maybe_reexec_venv_for_check = _maybe_reexec_venv

if __name__ == "__main__":
    _maybe_reexec_venv(sys.argv[1:])

from cowork import cli as _cli

status = _cli.status
check = _cli.check
doctor = _cli.doctor
git_preflight = _cli.git_preflight


def main(argv=None):
    _maybe_reexec_venv(argv)
    return _cli.main(argv)


if __name__ == "__main__":
    sys.exit(main())
