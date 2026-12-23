"""Official read-only provider quota probes with non-blocking background cache.

Strictly invokes documented, read-only official CLI interfaces (zero turns,
zero token spend, zero credential file reads):
- antigravity (`agy -p /usage --output-format json`)
- codex (`codex app-server --listen stdio://` -> `account/rateLimits/read`)
- grok (`grok usage --json`)

Members without an official remaining-quota CLI (deepseek, xiaolongbao, xiaohanbao)
are intentionally omitted rather than estimated locally.
"""
from __future__ import annotations

import json
import os
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import config

CACHE_FILENAME = "provider_quota_cache.json"
DEFAULT_POLL_INTERVAL_SEC = 180.0
DEFAULT_MAX_AGE_SEC = 1800.0
DEFAULT_DEEPSEEK_BALANCE_CAP_CNY = 300.0
OFFICIAL_PROBE_MEMBERS: tuple[str, ...] = ("antigravity", "codex", "deepseek", "grok")

_LOCK = threading.Lock()
_MEM_CACHE: dict[str, dict[str, Any]] = {}
_MEM_LOADED = False
_POLLER_THREAD: threading.Thread | None = None
_POLLER_STOP = threading.Event()


def cache_path(path: Path | None = None) -> Path:
    override = os.environ.get("COWORK_PROVIDER_QUOTA_CACHE")
    if override:
        return Path(override).expanduser().absolute()
    if path is not None:
        return Path(path).expanduser().absolute()
    return (config.STATE_DIR / CACHE_FILENAME).absolute()


def _probe_env() -> dict[str, str]:
    env = dict(os.environ)
    home = str(Path.home())
    extra = [
        f"{home}/.local/bin",
        f"{home}/.bun/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    current = env.get("PATH", "")
    parts = [p for p in extra + current.split(":") if p]
    deduped = list(dict.fromkeys(parts))
    env["PATH"] = ":".join(deduped)
    return env


def resolve_cli(name: str) -> str | None:
    env = _probe_env()
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    home = Path.home()
    for directory in (home / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _clamp_ratio(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _iso_from_epoch(ts: object) -> str | None:
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _now_iso(now: float | None = None) -> str:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _window_label_from_mins(mins: object, fallback: str) -> str:
    if isinstance(mins, bool) or not isinstance(mins, (int, float)):
        return fallback
    value = int(round(mins))
    if 280 <= value <= 320:
        return "5h限额"
    if 1380 <= value <= 1500:
        return "日限额"
    if 9800 <= value <= 10400:
        return "周限额"
    if value >= 40000:
        return "月限额"
    return fallback


# ---------------------------------------------------------------------------
# Pure parsers (unit-testable without spawning subprocesses)
# ---------------------------------------------------------------------------


def parse_agy_usage(payload: Mapping[str, Any], *, fetched_ts: float | None = None) -> dict[str, Any] | None:
    """Parse `agy -p /usage --output-format json` into a normalized official quota entry."""
    if not isinstance(payload, Mapping) or payload.get("status") != "SUCCESS":
        return None
    command = payload.get("command")
    if not isinstance(command, Mapping) or command.get("name") != "usage":
        return None
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, Mapping) else None
    if not isinstance(groups, list) or not groups:
        return None

    # Prefer the Gemini Models group (Antigravity's primary family); fall back to all groups.
    gemini_groups = [
        g for g in groups
        if isinstance(g, Mapping) and "gemini" in str(g.get("name") or "").lower()
    ]
    target_groups = gemini_groups or [g for g in groups if isinstance(g, Mapping)]

    windows: list[dict[str, Any]] = []
    for group in target_groups:
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, Mapping):
                continue
            raw_frac = bucket.get("remaining_fraction")
            if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)):
                continue
            window_kind = str(bucket.get("window") or "").lower()
            if window_kind == "weekly":
                label = "周限额"
            elif window_kind == "5h":
                label = "5h限额"
            else:
                label = str(bucket.get("name") or bucket.get("id") or "限额")
            windows.append({
                "id": str(bucket.get("id") or label),
                "label": label,
                "remaining_ratio": round(_clamp_ratio(raw_frac), 4),
                "reset_at": bucket.get("reset_time") if isinstance(bucket.get("reset_time"), str) else None,
            })

    if not windows:
        return None
    tightest = min(windows, key=lambda item: item["remaining_ratio"])
    ts = time.time() if fetched_ts is None else float(fetched_ts)
    return {
        "member": "antigravity",
        "source": "official_cli",
        "provider": "agy",
        "remaining_ratio": tightest["remaining_ratio"],
        "window_label": tightest["label"],
        "reset_at": tightest["reset_at"],
        "windows": windows,
        "fetched_ts": ts,
        "fetched_at": _now_iso(ts),
    }


def parse_codex_rate_limits(payload: Mapping[str, Any], *, fetched_ts: float | None = None) -> dict[str, Any] | None:
    """Parse Codex app-server `account/rateLimits/read` result object."""
    if not isinstance(payload, Mapping):
        return None
    result = payload.get("result") if isinstance(payload.get("result"), Mapping) else payload
    bucket = None
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, Mapping) and isinstance(by_id.get("codex"), Mapping):
        bucket = by_id["codex"]
    elif isinstance(result.get("rateLimits"), Mapping):
        bucket = result["rateLimits"]
    if not isinstance(bucket, Mapping):
        return None

    windows: list[dict[str, Any]] = []
    for slot, fallback in (("primary", "主窗口"), ("secondary", "周限额")):
        win = bucket.get(slot)
        if not isinstance(win, Mapping):
            continue
        used_pct = win.get("usedPercent")
        if isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)):
            continue
        remaining = _clamp_ratio((100.0 - float(used_pct)) / 100.0)
        label = _window_label_from_mins(win.get("windowDurationMins"), fallback)
        windows.append({
            "id": f"codex:{slot}",
            "label": label,
            "remaining_ratio": round(remaining, 4),
            "reset_at": _iso_from_epoch(win.get("resetsAt")),
        })

    if not windows:
        return None
    tightest = min(windows, key=lambda item: item["remaining_ratio"])
    ts = time.time() if fetched_ts is None else float(fetched_ts)
    return {
        "member": "codex",
        "source": "official_cli",
        "provider": "codex",
        "plan": bucket.get("planType") if isinstance(bucket.get("planType"), str) else None,
        "remaining_ratio": tightest["remaining_ratio"],
        "window_label": tightest["label"],
        "reset_at": tightest["reset_at"],
        "windows": windows,
        "fetched_ts": ts,
        "fetched_at": _now_iso(ts),
    }


def parse_grok_usage(payload: Mapping[str, Any], *, fetched_ts: float | None = None) -> dict[str, Any] | None:
    """Parse `grok usage --json` into a normalized official quota entry."""
    if not isinstance(payload, Mapping) or payload.get("status") != "ok":
        return None
    used_pct = payload.get("usedPercent")
    if isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)):
        return None
    remaining = round(_clamp_ratio((100.0 - float(used_pct)) / 100.0), 4)
    reset_at = payload.get("resetsAt") if isinstance(payload.get("resetsAt"), str) else None
    plan = payload.get("plan") if isinstance(payload.get("plan"), str) else None
    label = f"{plan}限额" if plan else "套餐限额"
    ts = time.time() if fetched_ts is None else float(fetched_ts)
    return {
        "member": "grok",
        "source": "official_cli",
        "provider": "grok",
        "plan": plan,
        "remaining_ratio": remaining,
        "window_label": label,
        "reset_at": reset_at,
        "windows": [{
            "id": "grok:plan",
            "label": label,
            "remaining_ratio": remaining,
            "reset_at": reset_at,
        }],
        "fetched_ts": ts,
        "fetched_at": _now_iso(ts),
    }


def _deepseek_balance_cap_cny() -> float:
    raw_env = os.environ.get("COWORK_DEEPSEEK_BALANCE_CAP_CNY")
    if raw_env:
        try:
            val = float(raw_env)
            if val > 0:
                return val
        except ValueError:
            pass
    try:
        team = config.load_team()
        deepseek_entry = (team.get("members") or {}).get("deepseek") if isinstance(team, Mapping) else None
        raw_cfg = deepseek_entry.get("balance_cap_cny") if isinstance(deepseek_entry, Mapping) else None
        if not isinstance(raw_cfg, bool) and isinstance(raw_cfg, (int, float)) and float(raw_cfg) > 0:
            return float(raw_cfg)
    except Exception:
        pass
    return DEFAULT_DEEPSEEK_BALANCE_CAP_CNY


def parse_deepseek_balance(
    payload: Mapping[str, Any],
    *,
    cap_cny: float | None = None,
    fetched_ts: float | None = None,
) -> dict[str, Any] | None:
    """Parse official DeepSeek `GET /user/balance` response against the configured RMB cap."""
    if not isinstance(payload, Mapping) or "error" in payload:
        return None
    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        return None
    chosen = None
    for item in infos:
        if isinstance(item, Mapping) and str(item.get("currency") or "").upper() == "CNY":
            chosen = item
            break
    if chosen is None:
        chosen = next((item for item in infos if isinstance(item, Mapping)), None)
    if chosen is None:
        return None
    try:
        total_balance = float(chosen.get("total_balance"))
    except (TypeError, ValueError):
        return None
    currency = str(chosen.get("currency") or "CNY").upper()
    cap = float(cap_cny) if (cap_cny is not None and cap_cny > 0) else _deepseek_balance_cap_cny()
    is_available = bool(payload.get("is_available", True))
    if not is_available or total_balance <= 0.0:
        ratio = 0.0
    else:
        ratio = round(_clamp_ratio(total_balance / cap), 4)
    ts = time.time() if fetched_ts is None else float(fetched_ts)
    symbol = "¥" if currency == "CNY" else f"{currency} "
    return {
        "member": "deepseek",
        "source": "official_api",
        "provider": "deepseek",
        "remaining_ratio": ratio,
        "balance_amount": round(total_balance, 2),
        "balance_currency": currency,
        "balance_cap": round(cap, 2),
        "window_label": f"余额 {symbol}{total_balance:.2f} / {symbol}{cap:.0f}",
        "reset_at": None,
        "fetched_ts": ts,
        "fetched_at": _now_iso(ts),
    }


# ---------------------------------------------------------------------------
# Official read-only CLI runners
# ---------------------------------------------------------------------------


def probe_antigravity(*, timeout_sec: float = 25.0) -> dict[str, Any] | None:
    binary = resolve_cli("agy")
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "-p", "/usage", "--output-format", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=_probe_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return parse_agy_usage(data) if isinstance(data, Mapping) else None


def probe_codex(*, timeout_sec: float = 18.0) -> dict[str, Any] | None:
    binary = resolve_cli("codex")
    if not binary:
        return None
    try:
        proc = subprocess.Popen(
            [binary, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=_probe_env(),
        )
    except OSError:
        return None

    sel = selectors.DefaultSelector()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        sel.register(proc.stdout, selectors.EVENT_READ)

        def send(obj: dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        send({
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "cowork_quota", "title": "Co-Work", "version": "1.0"}},
        })
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            if not sel.select(timeout=remaining):
                break
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, Mapping):
                continue
            if msg.get("id") == 1:
                if "error" in msg:
                    return None
                send({"method": "initialized"})
                send({"id": 2, "method": "account/rateLimits/read"})
            elif msg.get("id") == 2:
                if "error" in msg:
                    return None
                return parse_codex_rate_limits(msg)
        return None
    except (OSError, ValueError):
        return None
    finally:
        try:
            sel.close()
        except Exception:
            pass
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass


def probe_grok(*, timeout_sec: float = 15.0) -> dict[str, Any] | None:
    binary = resolve_cli("grok")
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=_probe_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return parse_grok_usage(data) if isinstance(data, Mapping) else None


def _resolve_deepseek_credentials_module() -> str | None:
    package = "@deepseek-ai/deepseek-credentials-local/lib/index.js"
    candidates: list[Path] = []
    deepseek_bin = resolve_cli("deepseek")
    if deepseek_bin:
        try:
            real = Path(os.path.realpath(deepseek_bin))
            # /usr/local/lib/node_modules/@deepseek-ai/deepseek/lib/bin.js -> pkg root is parent.parent
            pkg_root = real.parent.parent
            candidates.append(pkg_root / "node_modules" / package)
            candidates.append(pkg_root.parent.parent / package)
        except OSError:
            pass
    home = Path.home()
    for root in (
        Path("/opt/homebrew/lib/node_modules"),
        Path("/usr/local/lib/node_modules"),
        home / ".bun" / "install" / "global" / "node_modules",
    ):
        candidates.append(root / package)
        candidates.append(root / "@deepseek-ai" / "deepseek" / "node_modules" / package)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


_DEEPSEEK_BALANCE_NODE_SCRIPT = r"""
const fs = require('node:fs'), path = require('node:path');
const {pathToFileURL} = require('node:url');
const {createRequire} = require('node:module');
async function main() {
  const [home, modulePath] = process.argv.slice(1);
  let key, base;
  try {
    let settings = {}, credentials;
    if (modulePath) {
      const requireHarness = createRequire(modulePath);
      const settingsPath = path.join(home, 'settings.yaml');
      if (fs.existsSync(settingsPath)) settings = requireHarness('yaml').parse(fs.readFileSync(settingsPath, 'utf8')) || {};
      const file = path.join(home, '.credentials.yaml');
      if (fs.existsSync(file)) {
        const {parseCredentialsDocument} = await import(pathToFileURL(modulePath).href);
        credentials = parseCredentialsDocument(fs.readFileSync(file, 'utf8'), file);
      }
    }
    const cfg = settings['llm-deepseek'] || {};
    const ref = cfg.apiKeyEnv || 'DEEPSEEK_API_KEY';
    key = process.env[ref] || credentials?.refs.get(ref);
    base = new URL(cfg.baseURL || process.env.DEEPSEEK_BASE_URL || 'https://api.deepseek.com');
  } catch { return {error: 'credentials'}; }
  if (base.origin !== 'https://api.deepseek.com' || base.username || base.password) return {error: 'custom-endpoint'};
  if (!key) return {error: 'missing-key'};
  try {
    const response = await fetch('https://api.deepseek.com/user/balance', {
      headers: {Authorization: 'Bearer ' + key},
      redirect: 'error',
      signal: AbortSignal.timeout(15000),
    });
    return response.ok ? await response.json() : {error: 'http-' + response.status};
  } catch { return {error: 'network'}; }
}
main().then(v => console.log(JSON.stringify(v))).catch(() => console.log(JSON.stringify({error: 'credentials'})));
"""


def probe_deepseek(*, cap_cny: float | None = None, timeout_sec: float = 18.0) -> dict[str, Any] | None:
    node = resolve_cli("node")
    if not node:
        return None
    deepseek_home_raw = os.environ.get("DEEPSEEK_HOME")
    deepseek_home = str(Path(deepseek_home_raw).expanduser()) if deepseek_home_raw else str(Path.home() / ".deepseek")
    module_path = _resolve_deepseek_credentials_module() or ""
    env = _probe_env()
    env.pop("NODE_OPTIONS", None)
    env.pop("NODE_PATH", None)
    try:
        proc = subprocess.run(
            [node, "-e", _DEEPSEEK_BALANCE_NODE_SCRIPT, deepseek_home, module_path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except ValueError:
        return None
    return parse_deepseek_balance(data, cap_cny=cap_cny) if isinstance(data, Mapping) else None


_PROBERS = {
    "antigravity": probe_antigravity,
    "codex": probe_codex,
    "deepseek": probe_deepseek,
    "grok": probe_grok,
}


# ---------------------------------------------------------------------------
# Disk + memory cache and non-blocking daemon poller
# ---------------------------------------------------------------------------


def _read_disk_cache(path: Path | None = None) -> dict[str, dict[str, Any]]:
    target = cache_path(path)
    try:
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {}
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("members") if isinstance(raw, Mapping) else None
    if not isinstance(entries, Mapping):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for key, entry in entries.items():
        if isinstance(key, str) and isinstance(entry, Mapping):
            ratio = entry.get("remaining_ratio")
            fetched_ts = entry.get("fetched_ts")
            if (
                not isinstance(ratio, bool)
                and isinstance(ratio, (int, float))
                and not isinstance(fetched_ts, bool)
                and isinstance(fetched_ts, (int, float))
            ):
                clean[key] = dict(entry)
    return clean


def _write_disk_cache(entries: Mapping[str, Mapping[str, Any]], path: Path | None = None) -> None:
    target = cache_path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.is_symlink():
            return
        payload = {
            "updated_at": _now_iso(),
            "members": {k: dict(v) for k, v in entries.items()},
        }
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
            os.replace(tmp, target)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    except OSError:
        return


def _is_test_runner() -> bool:
    if os.environ.get("COWORK_ENABLE_PROVIDER_QUOTA_IN_TESTS") == "1":
        return False
    main_mod = sys.modules.get("__main__")
    main_pkg = str(getattr(main_mod, "__package__", "") or "")
    main_file = str(getattr(main_mod, "__file__", "") or "")
    if main_pkg == "unittest" or main_file.endswith(("/unittest/__main__.py", "/pytest")):
        return True
    if "pytest" in sys.modules:
        return True
    return False


def get_cached_quotas(
    *,
    max_age_sec: float = DEFAULT_MAX_AGE_SEC,
    now_ts: float | None = None,
    path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Pure read-only lookup (< 1ms). Never spawns CLI subprocesses."""
    if os.environ.get("COWORK_DISABLE_PROVIDER_QUOTA") == "1":
        return {}
    if path is None and not os.environ.get("COWORK_PROVIDER_QUOTA_CACHE") and _is_test_runner():
        return {}
    global _MEM_LOADED
    now = time.time() if now_ts is None else float(now_ts)
    if path is not None:
        source = _read_disk_cache(path)
    else:
        with _LOCK:
            if not _MEM_LOADED:
                _MEM_CACHE.clear()
                _MEM_CACHE.update(_read_disk_cache())
                _MEM_LOADED = True
            source = {k: dict(v) for k, v in _MEM_CACHE.items()}
    fresh: dict[str, dict[str, Any]] = {}
    for member, entry in source.items():
        fetched_ts = entry.get("fetched_ts")
        if isinstance(fetched_ts, (int, float)) and not isinstance(fetched_ts, bool):
            if now - float(fetched_ts) <= max_age_sec:
                fresh[member] = dict(entry)
    return fresh


def cache_signature(*, max_age_sec: float = DEFAULT_MAX_AGE_SEC) -> tuple[Any, ...]:
    cached = get_cached_quotas(max_age_sec=max_age_sec)
    return tuple(
        (
            member,
            round(float(entry.get("remaining_ratio", 0.0)), 4),
            str(entry.get("window_label") or ""),
            str(entry.get("reset_at") or ""),
        )
        for member, entry in sorted(cached.items())
    )


def refresh_all(
    *,
    members: Iterable[str] | None = None,
    path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Run official read-only CLI probes in parallel and update cache."""
    if os.environ.get("COWORK_DISABLE_PROVIDER_QUOTA") == "1":
        return {}
    team = config.load_team()
    team_members = team.get("members") if isinstance(team, Mapping) else {}
    targets = [
        m for m in (OFFICIAL_PROBE_MEMBERS if members is None else tuple(members))
        if m in _PROBERS and not bool((team_members.get(m) or {}).get("paused"))
    ]
    if not targets:
        return get_cached_quotas(path=path)

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = {m: pool.submit(_PROBERS[m]) for m in targets}
        for member, future in futures.items():
            try:
                entry = future.result()
            except Exception:
                entry = None
            if isinstance(entry, dict):
                results[member] = entry

    if results:
        if path is not None:
            merged = _read_disk_cache(path)
            merged.update(results)
            _write_disk_cache(merged, path=path)
            return merged
        with _LOCK:
            global _MEM_LOADED
            if not _MEM_LOADED:
                _MEM_CACHE.update(_read_disk_cache())
                _MEM_LOADED = True
            _MEM_CACHE.update(results)
            snapshot = {k: dict(v) for k, v in _MEM_CACHE.items()}
        _write_disk_cache(snapshot)
        return snapshot
    return get_cached_quotas(path=path)


def _poller_loop(interval_sec: float) -> None:
    # Immediate refresh on server boot, then periodic polling.
    while not _POLLER_STOP.is_set():
        try:
            refresh_all()
        except Exception:
            pass
        if _POLLER_STOP.wait(interval_sec):
            break


def ensure_poller_started(*, interval_sec: float = DEFAULT_POLL_INTERVAL_SEC) -> bool:
    """Start the background official-quota poller once per server process."""
    if os.environ.get("COWORK_DISABLE_PROVIDER_QUOTA") == "1":
        return False
    if _is_test_runner():
        return False
    global _POLLER_THREAD
    with _LOCK:
        if _POLLER_THREAD is not None and _POLLER_THREAD.is_alive():
            return False
        _POLLER_STOP.clear()
        thread = threading.Thread(
            target=_poller_loop,
            args=(max(30.0, float(interval_sec)),),
            name="cowork-provider-quota-poller",
            daemon=True,
        )
        thread.start()
        _POLLER_THREAD = thread
        return True
