#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${COWORK_MCP_PORT:-8765}"
HOST="${COWORK_MCP_HOST:-127.0.0.1}"
PATH_ENDPOINT="${COWORK_MCP_PATH:-/mcp}"
URL="http://${HOST}:${PORT}${PATH_ENDPOINT}"
PID_FILE="${COWORK_MCP_PID_FILE:-${ROOT}/state/cowork_http_mcp.pid}"
LOG_DIR="${ROOT}/state/logs"
LOG_FILE="${LOG_DIR}/cowork_http_mcp.log"
PYTHON_BIN="${ROOT}/tools/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]] && command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
fi
ENTRY_SCRIPT="${ROOT}/tools/cowork_mcp.py"

is_positive_pid() {
  local pid="${1:-}"
  [[ "${pid}" =~ ^[1-9][0-9]*$ ]]
}

matches_cowork_http_cmdline() {
  local cmdline="${1:-}"
  "${PYTHON_BIN}" - "${cmdline}" "${PYTHON_BIN}" "${ENTRY_SCRIPT}" "${PORT}" <<'PY'
import os
import re
import shlex
import sys

cmdline = sys.argv[1].strip()
python_bin = sys.argv[2]
entry_script = sys.argv[3]
target_port = sys.argv[4]

if not cmdline:
    sys.exit(1)

_PY_FLAG = re.compile(r"^-[BuOEsSI]+$")
_PY_EXE = re.compile(r"^python(?:3(?:\.\d+)?)?$")


def _valid_python_prefix(prefix: str) -> bool:
    prefix = prefix.strip()
    if not prefix:
        return False
    # Handle unquoted space-containing venv python path directly.
    for candidate in (python_bin, os.path.realpath(python_bin)):
        if prefix == candidate:
            return True
        if prefix.startswith(candidate + " "):
            tail = prefix[len(candidate) :].strip().split()
            return all(_PY_FLAG.match(tok) for tok in tail)
    try:
        tokens = shlex.split(prefix)
    except ValueError:
        return False
    if not tokens:
        return False
    exe = os.path.basename(tokens[0]).lower()
    if not _PY_EXE.fullmatch(exe):
        return False
    return all(_PY_FLAG.match(tok) for tok in tokens[1:])


# Locate exact entrypoint immediately after the python interpreter (+ optional flags).
rest: str | None = None
candidates = [entry_script, os.path.realpath(entry_script), "tools/cowork_mcp.py", "-m cowork.mcp_server"]
for marker in dict.fromkeys(candidates):
    needle = " " + marker
    idx = cmdline.find(needle)
    while idx != -1:
        end = idx + len(needle)
        if end == len(cmdline) or cmdline[end].isspace():
            prefix = cmdline[:idx]
            if _valid_python_prefix(prefix):
                rest = cmdline[end:].strip()
                break
        idx = cmdline.find(needle, idx + 1)
    if rest is not None:
        break

if rest is None:
    sys.exit(1)

try:
    args = shlex.split(rest)
except ValueError:
    args = rest.split()

if "--probe" in args:
    sys.exit(1)

transport = "stdio"
port = "8765"
i = 0
while i < len(args):
    arg = args[i]
    if arg == "--transport" and i + 1 < len(args):
        transport = args[i + 1]
        i += 2
    elif arg.startswith("--transport="):
        transport = arg.split("=", 1)[1]
        i += 1
    elif arg == "--port" and i + 1 < len(args):
        port = args[i + 1]
        i += 2
    elif arg.startswith("--port="):
        port = arg.split("=", 1)[1]
        i += 1
    else:
        i += 1

sys.exit(0 if transport == "streamable-http" and port == target_port else 1)
PY
}

is_cowork_mcp_pid() {
  local pid="${1:-}"
  is_positive_pid "${pid}" || return 1
  kill -0 "${pid}" 2>/dev/null || return 1
  local cmdline
  cmdline="$(ps -p "${pid}" -o command= 2>/dev/null || true)"
  [[ -n "${cmdline}" ]] && matches_cowork_http_cmdline "${cmdline}"
}

if [[ "${COWORK_MCP_LIB_ONLY:-0}" == "1" ]]; then
  return 0 2>/dev/null || exit 0
fi

MODE="daemon"
if [[ "${1:-}" == "--check-only" ]]; then
  MODE="check"
elif [[ "${1:-}" == "--foreground" ]]; then
  MODE="foreground"
elif [[ -n "${1:-}" ]]; then
  echo "Usage: $0 [--check-only|--foreground]" >&2
  exit 2
fi

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "[cowork-bridge] ERROR: missing python at ${PYTHON_BIN}" >&2
  exit 1
fi

if [[ "${MODE}" == "check" ]]; then
  exec "${PYTHON_BIN}" "${ENTRY_SCRIPT}" \
    --probe --host "${HOST}" --port "${PORT}" --path "${PATH_ENDPOINT}" --probe-retries 1
fi

mkdir -p "${LOG_DIR}"

LAUNCHD_LABEL="${COWORK_MCP_LAUNCHD_LABEL:-com.cowork.cowork.http_mcp}"
LAUNCHD_DOMAIN="gui/$(id -u)"
if [[ "${MODE}" == "daemon" \
   && "${COWORK_MCP_DISABLE_LAUNCHD:-0}" != "1" \
   && "${HOST}" == "127.0.0.1" \
   && "${PORT}" == "8765" \
   && "${PATH_ENDPOINT}" == "/mcp" ]] \
   && command -v launchctl >/dev/null 2>&1 \
   && launchctl print "${LAUNCHD_DOMAIN}/${LAUNCHD_LABEL}" >/dev/null 2>&1; then
  echo "[cowork-bridge] Restarting launchd service ${LAUNCHD_DOMAIN}/${LAUNCHD_LABEL} at ${URL}"
  launchctl kickstart -k "${LAUNCHD_DOMAIN}/${LAUNCHD_LABEL}"
  NEW_PID=""
  for _ in $(seq 1 20); do
    NEW_PID="$(launchctl print "${LAUNCHD_DOMAIN}/${LAUNCHD_LABEL}" 2>/dev/null | awk '/^\tpid = / {print $3; exit}')"
    if is_positive_pid "${NEW_PID}" && is_cowork_mcp_pid "${NEW_PID}"; then
      break
    fi
    sleep 0.25
  done
  if ! is_positive_pid "${NEW_PID}"; then
    echo "[cowork-bridge] ERROR: launchd did not report a running PID for ${LAUNCHD_LABEL}" >&2
    exit 1
  fi
  echo "${NEW_PID}" > "${PID_FILE}"
  if ! "${PYTHON_BIN}" "${ENTRY_SCRIPT}" \
    --probe --host "${HOST}" --port "${PORT}" --path "${PATH_ENDPOINT}" \
    --expected-pid "${NEW_PID}" \
    --probe-retries 20 --probe-interval 0.5; then
    echo "[cowork-bridge] ERROR: probe failed for launchd PID=${NEW_PID}; recent log:" >&2
    tail -n 40 "${LOG_FILE}" >&2 || true
    exit 1
  fi
  echo "[cowork-bridge] Ready (launchd PID=${NEW_PID}) at ${URL}. If an open chat cached old tools, refresh MCP or start a new chat."
  exit 0
fi

collect_verified_targets() {
  local pids=""
  if [[ -f "${PID_FILE}" ]]; then
    local saved_pid
    saved_pid="$(tr -d '[:space:]' < "${PID_FILE}" || true)"
    if is_positive_pid "${saved_pid}" && is_cowork_mcp_pid "${saved_pid}"; then
      pids="${saved_pid}"
    fi
  fi
  if command -v lsof >/dev/null 2>&1; then
    local listen_pids
    listen_pids="$(lsof -tiTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "${listen_pids}" ]]; then
      while IFS= read -r lpid; do
        [[ -z "${lpid}" ]] && continue
        if ! is_cowork_mcp_pid "${lpid}"; then
          echo "[cowork-bridge] ERROR: refusing to stop non-cowork listener on port ${PORT} (PID=${lpid})" >&2
          return 1
        fi
        pids="${pids}"$'\n'"${lpid}"
      done <<< "${listen_pids}"
    fi
  fi
  printf '%s\n' "${pids}" | awk 'NF && !seen[$0]++'
}

TARGET_PIDS="$(collect_verified_targets)"
if [[ -n "${TARGET_PIDS}" ]]; then
  echo "[cowork-bridge] Stopping verified cowork-bridge process(es) on port ${PORT}: $(echo "${TARGET_PIDS}" | tr '\n' ' ')"
  while IFS= read -r pid; do
    [[ -n "${pid}" ]] && is_cowork_mcp_pid "${pid}" && kill -TERM "${pid}" 2>/dev/null || true
  done <<< "${TARGET_PIDS}"

  for _ in $(seq 1 20); do
    STILL_ALIVE=""
    while IFS= read -r pid; do
      if [[ -n "${pid}" ]] && is_cowork_mcp_pid "${pid}"; then
        STILL_ALIVE="${STILL_ALIVE}"$'\n'"${pid}"
      fi
    done <<< "${TARGET_PIDS}"
    [[ -z "$(printf '%s' "${STILL_ALIVE}" | tr -d '[:space:]')" ]] && break
    sleep 0.25
  done

  # Re-verify ONLY original TARGET_PIDS before SIGKILL; never expand kill list.
  while IFS= read -r pid; do
    if [[ -n "${pid}" ]] && is_cowork_mcp_pid "${pid}"; then
      echo "[cowork-bridge] Force killing remaining cowork-bridge process: ${pid}"
      kill -KILL "${pid}" 2>/dev/null || true
    fi
  done <<< "${TARGET_PIDS}"
  sleep 0.25
fi

rm -f "${PID_FILE}"

if [[ "${MODE}" == "foreground" ]]; then
  exec "${ROOT}/tools/start_cowork_http_mcp.sh"
fi

echo "[cowork-bridge] Launching daemon HTTP MCP at ${URL} (log: ${LOG_FILE})"
nohup "${PYTHON_BIN}" "${ENTRY_SCRIPT}" \
  --transport streamable-http \
  --host "${HOST}" \
  --port "${PORT}" \
  --path "${PATH_ENDPOINT}" \
  >> "${LOG_FILE}" 2>&1 < /dev/null &
NEW_PID=$!
echo "${NEW_PID}" > "${PID_FILE}"

if ! "${PYTHON_BIN}" "${ENTRY_SCRIPT}" \
  --probe --host "${HOST}" --port "${PORT}" --path "${PATH_ENDPOINT}" \
  --expected-pid "${NEW_PID}" \
  --probe-retries 20 --probe-interval 0.5; then
  echo "[cowork-bridge] ERROR: probe failed for PID=${NEW_PID}; recent log:" >&2
  tail -n 40 "${LOG_FILE}" >&2 || true
  exit 1
fi

if ! is_cowork_mcp_pid "${NEW_PID}"; then
  echo "[cowork-bridge] ERROR: launched process PID=${NEW_PID} is not alive; recent log:" >&2
  tail -n 40 "${LOG_FILE}" >&2 || true
  exit 1
fi

echo "[cowork-bridge] Ready (PID=${NEW_PID}) at ${URL}. If an open chat cached old tools, refresh MCP or start a new chat."
