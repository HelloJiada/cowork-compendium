#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${COWORK_MCP_PORT:-8765}"
HOST="${COWORK_MCP_HOST:-127.0.0.1}"
PATH_ENDPOINT="${COWORK_MCP_PATH:-/mcp}"

echo "[cowork-bridge] Launching host HTTP MCP at http://${HOST}:${PORT}${PATH_ENDPOINT}"
echo "[cowork-bridge] Press Ctrl+C to stop."

exec "${ROOT}/tools/.venv/bin/python" "${ROOT}/tools/cowork_mcp.py" \
  --transport streamable-http \
  --host "${HOST}" \
  --port "${PORT}" \
  --path "${PATH_ENDPOINT}"
