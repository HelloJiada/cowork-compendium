#!/usr/bin/env python3
"""Compatibility shim delegating team gates to src/cowork/gate.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork.cli import gate_main
from cowork.config import TEAM_FILE, load_team
from cowork.gate import check_delivery, check_role, evidence

__all__ = ["TEAM_FILE", "load_team", "evidence", "check_role", "check_delivery", "main"]


def main(argv=None):
    return gate_main(argv)


if __name__ == "__main__":
    sys.exit(main())
