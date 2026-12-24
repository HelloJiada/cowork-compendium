"""Shared test helpers for isolating operational member pauses from legacy unit tests."""

from __future__ import annotations

import unittest
import tempfile
import os
from pathlib import Path
from unittest.mock import patch

from cowork import budget, cli, config, dispatch, gate, monitor, pm as pm_mod, quota, sessions, terminal


def patch_unpaused_team(testcase: unittest.TestCase, *, pm=None, headless=False) -> None:
    """Strip operational `paused` flags when loading the default config/team.json.

    Explicit `load_team(custom_path)` calls are left untouched so schema and
    custom-config tests continue to validate exact file contents.
    """
    real_load = config.load_team

    def _unpaused_load(path=None):
        data = real_load(path)
        if path is None:
            if headless:
                # Test-local protocol fixtures only. Never change the on-disk policy.
                data["policies"]["headless_allowed_members"] = list(data["members"])
            if pm is not None:
                data["pm"] = pm
            for cfg in data["members"].values():
                cfg.pop("paused", None)
                cfg.pop("paused_reason", None)
        return data

    for target in (config, gate, quota, dispatch, cli, pm_mod):
        p = patch.object(target, "load_team", side_effect=_unpaused_load)
        p.start()
        testcase.addCleanup(p.stop)
    session_dir = tempfile.TemporaryDirectory()
    testcase.addCleanup(session_dir.cleanup)
    p = patch.object(sessions, "BINDINGS_FILE", Path(session_dir.name) / "main_sessions" / "bindings.json")
    p.start()
    testcase.addCleanup(p.stop)
    p = patch.object(sessions, "TASK_SESSIONS_FILE", Path(session_dir.name) / "sessions" / "task_sessions.json")
    p.start()
    testcase.addCleanup(p.stop)
    p = patch.object(budget, "LEDGER_FILE", Path(session_dir.name) / "usage" / "ledger.jsonl")
    p.start()
    testcase.addCleanup(p.stop)
    p = patch.object(quota, "COOLDOWN_FILE", Path(session_dir.name) / "quota_cooldowns.json")
    p.start()
    testcase.addCleanup(p.stop)
    p = patch.object(terminal, "TERMINAL_DIR", Path(session_dir.name) / "terminal")
    p.start()
    testcase.addCleanup(p.stop)
    p = patch.object(monitor, "MONITOR_DIR", Path(session_dir.name) / "monitor")
    p.start()
    testcase.addCleanup(p.stop)
    env = patch.dict(os.environ, {
        "COWORK_TERMINAL_AUTO_OPEN": "0",
        "COWORK_MONITOR_DIR": str(Path(session_dir.name) / "monitor"),
    })
    env.start()
    testcase.addCleanup(env.stop)
    # Claim an explicit test main session in the isolated temp bindings file
    # (no static team["pm"] fallback exists anymore).
    _PM_TO_MAIN_CLI = {
        "antigravity": "antigravity",
        "agy_worker": "agy",
        "gemini_pi": "pi",
        "codex": "codex",
        "claude": "claude",
        "deepseek": "deepseek",
        "grok": "grok",
        "doubao": "doubao",
        "codebuddy": "codebuddy",
        "aws_quick": "aws_quick",
    }
    test_main_cli = _PM_TO_MAIN_CLI.get(pm or "antigravity", "antigravity")
    sessions.set_active_main((test_main_cli, "test-main-session"))
