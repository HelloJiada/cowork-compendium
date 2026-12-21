#!/usr/bin/env python3
"""Compatibility entry point for the cowork MCP server."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from cowork.mcp_server import run

if __name__ == "__main__":
    run()
