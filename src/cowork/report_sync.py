"""Keep the local compendium report current during HTTP service only."""

from contextlib import contextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time

_ROOT = Path(__file__).resolve().parents[2]
_RENDERER = 'tools/render_compendium_html.py'
_INPUTS = (
    'config/team.json',
    'config/guide.json',
    'state/sessions/bindings.json',
    'state/quota_cooldowns.json',
    'tools/compendium.html',
    _RENDERER,
)
_REPORT = 'reports/compendium-visualization.html'


def _stamp(path: Path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _render(root: Path, stop: threading.Event) -> None:
    # The renderer validates inputs and atomically replaces the report.
    command = [sys.executable, '-B', _RENDERER]
    with subprocess.Popen(command, cwd=root, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
        deadline = time.monotonic() + 30
        while child.poll() is None:
            if stop.wait(0.1):
                child.kill()
                return
            if time.monotonic() >= deadline:
                child.kill()
                raise subprocess.TimeoutExpired(command, 30)
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command)


def _cooldown_token(root: Path, now: datetime | None = None) -> tuple:
    """Change when a cooldown record expires so the watcher re-renders availability."""
    path = root / 'state/quota_cooldowns.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ()
    records = data.get('cooldowns') if isinstance(data, dict) else None
    if not isinstance(records, dict):
        return ()
    current = now or datetime.now().astimezone()
    active = []
    for member, record in records.items():
        if not isinstance(record, dict) or not isinstance(record.get('reset_at'), str):
            continue
        try:
            reset = datetime.fromisoformat(record['reset_at'].replace('Z', '+00:00'))
        except ValueError:
            continue
        if reset.tzinfo is None:
            reset = reset.replace(tzinfo=current.tzinfo)
        if reset > current:
            active.append((str(member), reset.isoformat()))
    return tuple(sorted(active))


def _watch(root: Path, stop: threading.Event, interval: float) -> None:
    last_success = None
    failed = False
    while not stop.is_set():
        try:
            current = tuple(_stamp(root / path) for path in _INPUTS) + (_cooldown_token(root),)
            if current != last_success or not (root / _REPORT).is_file():
                _render(root, stop)
                # Record the pre-render snapshot so concurrent edits trigger another pass.
                last_success = current
            failed = False
        except (OSError, subprocess.SubprocessError) as exc:
            if not failed:
                logging.warning('Report sync failed; will retry: %s', exc)
            failed = True
            last_success = None
        stop.wait(interval)


@contextmanager
def report_sync(root: Path = _ROOT, interval: float = 3.0):
    stop = threading.Event()
    worker = threading.Thread(target=_watch, args=(root, stop, interval),
                              name='cowork-report-sync', daemon=True)
    try:
        worker.start()
    except (RuntimeError, OSError) as exc:
        logging.warning('Report sync unavailable: %s', exc)
        yield
        return
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=2)
