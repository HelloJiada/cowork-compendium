#!/usr/bin/env python3
"""Compatibility shim delegating Web A/B gates to src/cowork/gate.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork.cli import gate_main
from cowork.gate import (
    CODE_KINDS,
    KINDS,
    WEB_CHANNELS as WEB,
    WEB_FIRST_KINDS,
    check_dispatch,
    check_review,
    evidence,
    json_evidence,
    nonempty,
    pool_evidence,
    web_receipt,
)

__all__ = [
    "CODE_KINDS",
    "WEB_FIRST_KINDS",
    "KINDS",
    "WEB",
    "evidence",
    "json_evidence",
    "nonempty",
    "pool_evidence",
    "web_receipt",
    "check_dispatch",
    "check_review",
    "main",
]


def main(argv=None):
    return gate_main(argv)


if __name__ == "__main__":
    sys.exit(main())
