"""Tests for the macOS native Co-Work pill lifecycle manager and CLI contract."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli
from cowork.pill import manager


class FakeProcess:
    def __init__(self, pid: int, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.waited = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = -signal.SIGTERM

    def wait(self, timeout: float | None = None) -> int | None:
        self.waited = True
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -signal.SIGKILL


class ForegroundFakeProcess(FakeProcess):
    def __init__(self, pid: int, final_code: int = 0) -> None:
        super().__init__(pid, returncode=None)
        self.final_code = final_code
        self.wait_entered = threading.Event()
        self.release = threading.Event()

    def wait(self, timeout: float | None = None) -> int | None:
        self.waited = True
        self.wait_entered.set()
        if not self.release.wait(timeout=5.0):
            return -1
        self.returncode = self.final_code
        return self.final_code


def _successful_compile(calls: list[list[str]]):
    def fake_run(command, **kwargs):
        calls.append(list(command))
        if "-o" not in command:
            raise AssertionError(f"missing -o in {command}")
        output = Path(command[command.index("-o") + 1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"fake-pill-binary")
        output.chmod(0o755)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return fake_run


class PillTestBase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.source = self.root / "src" / "cowork" / "pill" / "CoWorkPill.swift"
        self.source.parent.mkdir(parents=True)
        self.source.write_text("// swift fixture\n", encoding="utf-8")
        self.state = self.root / "state"
        self.root_guard = patch.object(manager, "ROOT", self.root)
        self.state_guard = patch.object(manager, "STATE_DIR", self.state)
        self.root_guard.start()
        self.state_guard.start()
        self.addCleanup(self.root_guard.stop)
        self.addCleanup(self.state_guard.stop)

    def build_fake(self, *, force: bool = False) -> dict:
        calls: list[list[str]] = []
        with patch.object(manager, "_swiftc_binary", return_value="swiftc"), patch.object(
            manager.subprocess, "run", side_effect=_successful_compile(calls)
        ):
            result = manager.build_pill(force=force)
        result["_calls"] = calls
        return result


class PillPathAndBuildTests(PillTestBase):
    def test_paths_and_source_sha(self):
        self.assertEqual(manager.source_path(), self.source)
        self.assertEqual(manager.binary_path(), self.state / "bin" / "cowork-pill")
        self.assertEqual(manager.hash_path(), self.state / "bin" / "cowork-pill.sha256")
        self.assertEqual(manager.pid_path(), self.state / "bin" / "cowork-pill.pid")
        self.assertEqual(manager.log_path(), self.state / "monitor" / "pill.log")
        digest = manager.source_sha256()
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, __import__("hashlib").sha256(self.source.read_bytes()).hexdigest())

    def test_symlink_paths_are_rejected(self):
        outside = self.root / "outside.swift"
        outside.write_text("// outside\n", encoding="utf-8")
        self.source.unlink()
        self.source.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "软链接"):
            manager.source_sha256()
        with self.assertRaisesRegex(ValueError, "软链接"):
            manager.build_pill()

        # Symlinked pid / binary / log paths must also be refused.
        self.source.unlink()
        self.source.write_text("// restored\n", encoding="utf-8")
        bin_dir = self.state / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (self.state / "target").write_text("x", encoding="utf-8")
        (bin_dir / "cowork-pill.pid").symlink_to(self.state / "target")
        with self.assertRaisesRegex(ValueError, "软链接"):
            manager.pid_path()

        (bin_dir / "cowork-pill.pid").unlink()
        (self.state / "monitor").mkdir()
        (self.state / "outside-log").write_text("", encoding="utf-8")
        (self.state / "monitor" / "pill.log").symlink_to(self.state / "outside-log")
        with self.assertRaisesRegex(ValueError, "软链接"):
            manager.log_path()

    def test_build_incremental_atomic_and_force(self):
        first = self.build_fake()
        self.assertTrue(first["ok"])
        self.assertTrue(first["built"])
        self.assertTrue(first["rebuilt"])
        self.assertFalse(first["up_to_date"])
        self.assertEqual(len(first["_calls"]), 1)
        command = first["_calls"][0]
        for flag in (
            "-parse-as-library",
            "-O",
            "-warnings-as-errors",
            "-swift-version",
            "6",
            "-module-cache-path",
            "-framework",
            "AppKit",
            "-framework",
            "SwiftUI",
        ):
            self.assertIn(flag, command)
        self.assertEqual(command[-1], str(self.source))
        binary = manager.binary_path()
        self.assertTrue(binary.is_file() and os.access(binary, os.X_OK))
        self.assertEqual(binary.read_bytes(), b"fake-pill-binary")
        self.assertEqual(manager.hash_path().read_text(encoding="ascii").strip(), manager.source_sha256())
        self.assertEqual([p.name for p in binary.parent.iterdir() if p.name.startswith(".")], [])

        second = self.build_fake()
        self.assertTrue(second["ok"])
        self.assertFalse(second["built"])
        self.assertTrue(second["up_to_date"])
        self.assertEqual(second["_calls"], [])

        forced = self.build_fake(force=True)
        self.assertTrue(forced["ok"])
        self.assertTrue(forced["built"])
        self.assertEqual(len(forced["_calls"]), 1)

        self.source.write_text("// swift fixture changed\n", encoding="utf-8")
        changed = self.build_fake()
        self.assertTrue(changed["ok"])
        self.assertTrue(changed["built"])
        self.assertEqual(len(changed["_calls"]), 1)
        self.assertEqual(manager.hash_path().read_text(encoding="ascii").strip(), manager.source_sha256())

    def test_build_missing_binary_with_matching_hash_rebuilds(self):
        built = self.build_fake()
        self.assertTrue(built["ok"])
        manager.binary_path().unlink()
        rebuilt = self.build_fake()
        self.assertTrue(rebuilt["ok"])
        self.assertTrue(rebuilt["built"])
        self.assertEqual(len(rebuilt["_calls"]), 1)

    def test_build_failure_preserves_previous_binary_and_cleans_temp(self):
        built = self.build_fake()
        self.assertTrue(built["ok"])
        old_binary = manager.binary_path().read_bytes()
        old_hash = manager.hash_path().read_text(encoding="ascii").strip()
        self.source.write_text("// broken revision\n", encoding="utf-8")
        with patch.object(manager, "_swiftc_binary", return_value="swiftc"), patch.object(
            manager.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["swiftc"], 1, stdout="", stderr="compile explosion"),
        ) as run:
            failed = manager.build_pill()
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["built"])
        self.assertIn("compile explosion", failed["reason"])
        run.assert_called_once()
        self.assertEqual(manager.binary_path().read_bytes(), old_binary)
        self.assertEqual(manager.hash_path().read_text(encoding="ascii").strip(), old_hash)
        self.assertEqual(
            [p.name for p in manager.binary_path().parent.iterdir() if p.name.startswith(".")], []
        )

    def test_build_timeout_is_reported(self):
        with patch.object(manager, "_swiftc_binary", return_value="swiftc"), patch.object(
            manager.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["swiftc"], 1),
        ):
            result = manager.build_pill()
        self.assertFalse(result["ok"])
        self.assertIn("swiftc 执行失败", result["reason"])

    def test_pill_lock_mode_reentrant_and_symlink_rejected(self):
        calls: list[list[str]] = []

        def fake_popen(args, **kwargs):
            proc = FakeProcess(4545)
            manager.pid_path().write_text("4545\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": True},
        ), patch.object(
            manager, "_swiftc_binary", return_value="swiftc"
        ), patch.object(
            manager.subprocess, "run", side_effect=_successful_compile(calls)
        ), patch.object(
            manager.subprocess, "Popen", side_effect=fake_popen
        ):
            result = manager.start_pill(force_rebuild=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["pid"], 4545)
        self.assertEqual(len(calls), 1)
        lock = manager.lock_path()
        self.assertTrue(lock.is_file())
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)

        lock.unlink()
        outside = self.root / "outside.lock"
        outside.write_text("", encoding="utf-8")
        lock.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "软链接"):
            with manager._pill_lock():
                pass


class PillStatusAndIdentityTests(PillTestBase):
    def test_status_fresh_and_stale(self):
        self.assertTrue(self.build_fake()["ok"])
        status = manager.pill_status()
        self.assertTrue(status["ok"])
        self.assertFalse(status["running"])
        self.assertIsNone(status["pid"])
        self.assertFalse(status["stale"])
        self.assertEqual(status["server_url"], manager.DEFAULT_SERVER_URL)
        self.assertEqual(status["source_sha256"], manager.source_sha256())
        self.assertTrue(status["binary_exists"])

        self.source.write_text("// newer source\n", encoding="utf-8")
        stale = manager.pill_status()
        self.assertTrue(stale["stale"])
        self.assertNotEqual(stale["stored_sha256"], stale["source_sha256"])

    def test_status_running_requires_pid_identity(self):
        self.assertTrue(self.build_fake()["ok"])
        pid_file = manager.pid_path()
        pid_file.write_text("4321\n", encoding="ascii")
        command = f"{manager.binary_path()} --server-url http://127.0.0.1:9999 --pid-file {pid_file}"
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager, "_process_command", return_value=command
        ):
            status = manager.pill_status()
        self.assertTrue(status["running"])
        self.assertEqual(status["pid"], 4321)
        self.assertEqual(status["server_url"], "http://127.0.0.1:9999")
        self.assertTrue(status["pid_identity_ok"])

        # PID reuse by an unrelated process must not be reported as running.
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager, "_process_command", return_value="/usr/bin/python3 -m http.server 9000"
        ):
            reused = manager.pill_status()
        self.assertFalse(reused["running"])
        self.assertIsNone(reused["pid"])
        self.assertTrue(reused["pid_file_present"])
        self.assertFalse(reused["pid_identity_ok"])

    def test_is_pill_command_strict_fallback_rejects_unrelated(self):
        expected = str(manager.binary_path())
        self.assertTrue(manager._is_pill_command(expected))
        self.assertTrue(manager._is_pill_command(expected + " --server-url http://127.0.0.1:8765"))
        self.assertTrue(manager._is_pill_command(expected + "\t--expanded"))
        self.assertFalse(manager._is_pill_command(expected + "evil --flag"))
        spaced = f"{self.root}/My Tools/bin/cowork-pill --server-url http://127.0.0.1:8765"
        self.assertFalse(manager._is_pill_command(spaced))
        self.assertFalse(manager._is_pill_command("cowork-pill --expanded"))
        self.assertFalse(manager._is_pill_command("/usr/local/bin/cowork-pill --server-url http://127.0.0.1:8765"))
        self.assertFalse(manager._is_pill_command(""))
        self.assertFalse(manager._is_pill_command("/usr/bin/python3 -m cowork.cli status"))
        self.assertFalse(manager._is_pill_command("/usr/bin/python3 /tmp/cowork-pill"))
        self.assertFalse(manager._is_pill_command("/usr/bin/python3 /tmp/cowork-pill --flag"))

    def test_is_pill_process_prefers_proc_pidpath_and_rejects_mismatch(self):
        expected = str(manager.binary_path().resolve())
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value=expected
        ):
            self.assertTrue(
                manager._is_pill_process(123, command="/usr/bin/python3 unrelated")
            )
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value="/usr/bin/python3"
        ):
            self.assertFalse(
                manager._is_pill_process(
                    123,
                    command=f"{manager.binary_path()} --server-url http://127.0.0.1:8765",
                )
            )
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager,
            "_process_command",
            return_value=f"{manager.binary_path()} --server-url http://127.0.0.1:8765",
        ):
            self.assertTrue(manager._is_pill_process(123))
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager,
            "_process_command",
            return_value="/usr/bin/python3 /tmp/cowork-pill --flag",
        ):
            self.assertFalse(manager._is_pill_process(123))

    def test_server_url_validation(self):
        self.assertEqual(manager._normalize_server_url(None), manager.DEFAULT_SERVER_URL)
        self.assertEqual(manager._normalize_server_url(""), manager.DEFAULT_SERVER_URL)
        self.assertEqual(manager._normalize_server_url("http://localhost:8765/"), "http://localhost:8765")
        self.assertEqual(manager._normalize_server_url("https://127.0.0.1:9000"), "https://127.0.0.1:9000")
        self.assertEqual(manager._normalize_server_url("http://[::1]:8765/"), "http://[::1]:8765")
        for bad in (
            "ftp://127.0.0.1:8765",
            "http://example.com:8765",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://user:pass@127.0.0.1:8765",
            "http://127.0.0.1:8765/api",
            "http://127.0.0.1:8765/?x=1",
            "http://127.0.0.1:8765/#frag",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                manager._normalize_server_url(bad)


class PillStartStopTests(PillTestBase):
    def _exercise_foreground_lock(self, call):
        entered = threading.Event()
        release = threading.Event()
        results: dict = {}
        errors: list[BaseException] = []
        proc = ForegroundFakeProcess(5555, final_code=0)
        proc.wait_entered = entered
        proc.release = release
        spawned: list[list[str]] = []

        def fake_popen(args, **kwargs):
            self.assertEqual(kwargs, {})
            spawned.append(list(args))
            pid_file = manager.pid_path()
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(f"{proc.pid}\n", encoding="ascii")
            return proc

        def worker():
            try:
                results["value"] = call()
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        with patch.object(
            manager, "build_pill", return_value={"ok": True, "built": True}
        ), patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            try:
                self.assertTrue(
                    entered.wait(timeout=5.0),
                    "foreground subprocess never started",
                )
                fd = os.open(str(manager.lock_path()), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            finally:
                release.set()
                thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive(), "foreground call did not finish after release")
        self.assertFalse(errors, errors)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0], str(manager.binary_path()))
        return results["value"]

    def test_start_foreground_releases_lock_while_blocking(self):
        result = self._exercise_foreground_lock(
            lambda: manager.start_pill(
                server_url="http://127.0.0.1:8765",
                foreground=True,
                initially_expanded=True,
            )
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["foreground"])
        self.assertTrue(result["started"])
        self.assertFalse(result["reused"])
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["server_url"], "http://127.0.0.1:8765")
        self.assertIn("pid_file", result)
        self.assertIn("binary", result)
        self.assertIn("build", result)

    def test_restart_foreground_releases_lock_while_blocking(self):
        result = self._exercise_foreground_lock(
            lambda: manager.restart_pill(
                server_url="http://localhost:9000/",
                foreground=True,
                initially_expanded=True,
            )
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["foreground"])
        self.assertTrue(result["restarted"])
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["server_url"], "http://localhost:9000")
        self.assertIn("stop", result)
        self.assertTrue(result["stop"]["ok"])

    def test_two_threads_foreground_start_spawn_single_instance(self):
        spawn_lock = threading.Lock()
        spawns: list[ForegroundFakeProcess] = []
        release = threading.Event()
        first_wait = threading.Event()

        def fake_popen(args, **kwargs):
            with spawn_lock:
                pid = 6100 + len(spawns)
                proc = ForegroundFakeProcess(pid, final_code=0)
                proc.release = release
                proc.wait_entered = first_wait
                spawns.append(proc)
                pid_file = manager.pid_path()
                pid_file.parent.mkdir(parents=True, exist_ok=True)
                pid_file.write_text(f"{pid}\n", encoding="ascii")
                return proc

        def fake_status():
            pid_file = manager.pid_path()
            if pid_file.is_file():
                raw = pid_file.read_text(encoding="ascii").strip()
                if raw.isdecimal():
                    return {
                        "ok": True,
                        "running": True,
                        "pid": int(raw),
                        "server_url": manager.DEFAULT_SERVER_URL,
                        "stale": False,
                    }
            return {"ok": True, "running": False, "pid": None, "stale": False}

        barrier = threading.Barrier(2)
        results: list[dict | None] = [None, None]
        errors: list[BaseException] = []

        def worker(index: int):
            try:
                barrier.wait(timeout=5.0)
                results[index] = manager.start_pill(foreground=True)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        with patch.object(
            manager, "pill_status", side_effect=fake_status
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": True}
        ), patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            threads = [
                threading.Thread(target=worker, args=(index,), daemon=True)
                for index in range(2)
            ]
            for thread in threads:
                thread.start()
            try:
                self.assertTrue(
                    first_wait.wait(timeout=5.0),
                    "first foreground child never started",
                )
                deadline = time.monotonic() + 3.0
                while (
                    any(result is None for result in results)
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                self.assertTrue(
                    any(result is not None for result in results),
                    "second concurrent start did not return while first blocked",
                )
            finally:
                release.set()
                for thread in threads:
                    thread.join(timeout=5.0)
        self.assertFalse(errors, errors)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(spawns), 1)
        completed = [result for result in results if result is not None]
        self.assertEqual(len(completed), 2)
        reused = [result for result in completed if result.get("reused")]
        foreground = [result for result in completed if result.get("foreground")]
        self.assertEqual(len(reused), 1)
        self.assertEqual(len(foreground), 1)
        self.assertTrue(reused[0]["ok"] and reused[0]["running"])
        self.assertFalse(reused[0]["started"])
        self.assertTrue(foreground[0]["ok"] and foreground[0]["started"])

    def test_restart_validates_all_arguments_before_stopping_running_pill(self):
        cases = (
            {"server_url": "http://example.com:8765"},
            {"selected_member": "ghost"},
            {"offset": "not-a-number"},
            {"demo_fly": "ghost"},
            {"demo_bubble": "ghost"},
            {"edge": "bottom"},
            {"edge": 1},
        )
        with patch.object(
            manager,
            "stop_pill",
            side_effect=AssertionError("invalid restart must not stop healthy pill"),
        ):
            for kwargs in cases:
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    manager.restart_pill(**kwargs)

    def test_start_is_idempotent_when_already_running(self):
        with patch.object(
            manager,
            "pill_status",
            return_value={
                "ok": True,
                "running": True,
                "pid": 777,
                "server_url": "http://127.0.0.1:8765",
                "stale": False,
            },
        ), patch.object(manager, "build_pill", side_effect=AssertionError("must not rebuild")), patch.object(
            manager.subprocess, "Popen", side_effect=AssertionError("must not spawn")
        ):
            result = manager.start_pill()
        self.assertTrue(result["ok"])
        self.assertTrue(result["running"])
        self.assertTrue(result["reused"])
        self.assertFalse(result["started"])
        self.assertEqual(result["pid"], 777)

    def test_start_background_writes_detached_process_and_pid(self):
        created: dict = {}

        def fake_popen(args, **kwargs):
            proc = FakeProcess(5555)
            created["args"] = list(args)
            created["kwargs"] = kwargs
            created["proc"] = proc
            pid_file = manager.pid_path()
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text("5555\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": True},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": True, "rebuilt": True}
        ) as build, patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            result = manager.start_pill(
                server_url="http://localhost:9000/",
                force_rebuild=True,
                initially_expanded=True,
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["running"])
        self.assertTrue(result["started"])
        self.assertFalse(result["reused"])
        self.assertEqual(result["pid"], 5555)
        build.assert_called_once_with(force=True)
        args = created["args"]
        self.assertEqual(args[0], str(manager.binary_path()))
        self.assertIn("--server-url", args)
        self.assertEqual(args[args.index("--server-url") + 1], "http://localhost:9000")
        self.assertIn("--expanded", args)
        self.assertEqual(args[args.index("--pid-file") + 1], str(manager.pid_path()))
        kwargs = created["kwargs"]
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.STDOUT)
        self.assertTrue(manager.log_path().parent.is_dir())

    def test_start_cleans_stale_pid_before_spawn(self):
        manager.pid_path().parent.mkdir(parents=True, exist_ok=True)
        manager.pid_path().write_text("999999\n", encoding="ascii")

        def fake_popen(args, **kwargs):
            proc = FakeProcess(5556)
            manager.pid_path().write_text("5556\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            result = manager.start_pill()
        self.assertTrue(result["ok"])
        self.assertEqual(result["pid"], 5556)

    def test_start_reports_immediate_exit_and_timeout(self):
        def exit_popen(args, **kwargs):
            kwargs["stdout"].write("fatal launch error\n")
            kwargs["stdout"].flush()
            return FakeProcess(6666, returncode=1)

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(manager.subprocess, "Popen", side_effect=exit_popen):
            exited = manager.start_pill()
        self.assertFalse(exited["ok"])
        self.assertFalse(exited["running"])
        self.assertIn("exit=1", exited["reason"])
        self.assertIn("fatal launch error", exited["reason"])

        def hanging_popen(args, **kwargs):
            return FakeProcess(7777, returncode=None)

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(manager, "START_TIMEOUT_SEC", 0.12), patch.object(
            manager.subprocess, "Popen", side_effect=hanging_popen
        ):
            timed_out = manager.start_pill()
        self.assertFalse(timed_out["ok"])
        self.assertIn("启动超时", timed_out["reason"])

    def test_start_timeout_kills_and_reaps_child(self):
        class StubbornProcess(FakeProcess):
            def __init__(self, pid: int) -> None:
                super().__init__(pid, returncode=None)
                self.wait_calls = 0

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, timeout: float | None = None) -> int | None:
                self.wait_calls += 1
                if self.returncode is None:
                    if self.wait_calls == 1:
                        raise subprocess.TimeoutExpired(["cowork-pill"], timeout or 1.0)
                    return None
                return self.returncode

            def kill(self) -> None:
                self.killed = True
                self.returncode = -signal.SIGKILL

        proc = StubbornProcess(8888)

        def stubborn_popen(args, **kwargs):
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(
            manager, "START_TIMEOUT_SEC", 0.06
        ), patch.object(
            manager.subprocess, "Popen", side_effect=stubborn_popen
        ):
            result = manager.start_pill()
        self.assertFalse(result["ok"])
        self.assertIn("启动超时", result["reason"])
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertGreaterEqual(proc.wait_calls, 2)

    def test_start_build_failure_and_foreground(self):
        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager,
            "build_pill",
            return_value={"ok": False, "built": False, "reason": "swiftc failed"},
        ), patch.object(manager.subprocess, "Popen", side_effect=AssertionError("no spawn")):
            failed = manager.start_pill()
        self.assertFalse(failed["ok"])
        self.assertIn("swiftc failed", failed["reason"])

        foreground_proc = ForegroundFakeProcess(7001, final_code=0)
        foreground_proc.release.set()
        foreground_call: dict = {}

        def fake_foreground_popen(args, **kwargs):
            foreground_call["args"] = list(args)
            foreground_call["kwargs"] = kwargs
            pid_file = manager.pid_path()
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text("7001\n", encoding="ascii")
            return foreground_proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": True}
        ), patch.object(
            manager.subprocess,
            "Popen",
            side_effect=fake_foreground_popen,
        ) as popen:
            foreground = manager.start_pill(
                server_url="http://127.0.0.1:8888/",
                foreground=True,
                initially_expanded=True,
            )
        self.assertTrue(foreground["ok"])
        self.assertTrue(foreground["foreground"])
        self.assertEqual(foreground["returncode"], 0)
        popen.assert_called_once()
        self.assertEqual(foreground_call["kwargs"], {})
        argv = foreground_call["args"]
        self.assertEqual(argv[argv.index("--server-url") + 1], "http://127.0.0.1:8888")
        self.assertIn("--expanded", argv)

    def test_stop_noop_and_stale_pid_cleanup(self):
        result = manager.stop_pill()
        self.assertTrue(result["ok"])
        self.assertFalse(result["stopped"])
        self.assertTrue(result["already_stopped"])

        pid_file = manager.pid_path()
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("not-a-pid\n", encoding="ascii")
        malformed = manager.stop_pill()
        self.assertTrue(malformed["ok"])
        self.assertTrue(malformed["cleaned_stale_pid_file"])
        self.assertFalse(pid_file.exists())

        pid_file.write_text("1234\n", encoding="ascii")
        with patch.object(manager, "_pid_alive", return_value=False), patch.object(
            manager.os, "kill", side_effect=AssertionError("must not signal dead pid")
        ):
            dead = manager.stop_pill()
        self.assertTrue(dead["ok"])
        self.assertFalse(dead["stopped"])
        self.assertTrue(dead["cleaned_stale_pid_file"])
        self.assertFalse(pid_file.exists())

    def test_stop_refuses_unrelated_pid_without_signal(self):
        pid_file = manager.pid_path()
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("4321\n", encoding="ascii")
        with patch.object(manager, "_pid_alive", return_value=True), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager, "_process_command", return_value="/usr/bin/python3 -m http.server"
        ), patch.object(manager.os, "kill", side_effect=AssertionError("must not signal unrelated pid")):
            result = manager.stop_pill()
        self.assertFalse(result["ok"])
        self.assertTrue(result["refused"])
        self.assertFalse(result["stopped"])
        self.assertIn("拒绝终止", result["reason"])
        self.assertFalse(pid_file.exists())

    def test_stop_graceful_sigterm_and_sigkill_timeout(self):
        pid_file = manager.pid_path()
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("2222\n", encoding="ascii")
        alive = {"value": True}
        signals: list[int] = []

        def kill(pid, sig):
            signals.append(sig)
            if sig == signal.SIGTERM:
                alive["value"] = False

        command = f"{manager.binary_path()} --server-url http://127.0.0.1:8765"
        with patch.object(manager, "_pid_alive", side_effect=lambda pid: alive["value"]), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager, "_process_command", return_value=command
        ), patch.object(manager.os, "kill", side_effect=kill):
            result = manager.stop_pill(timeout_sec=1.0)
        self.assertTrue(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertFalse(result["forced"])
        self.assertEqual(signals, [signal.SIGTERM])
        self.assertFalse(pid_file.exists())

        pid_file.write_text("3333\n", encoding="ascii")
        alive["value"] = True
        signals.clear()

        def stubborn_kill(pid, sig):
            signals.append(sig)
            if sig == signal.SIGKILL:
                alive["value"] = False

        with patch.object(manager, "_pid_alive", side_effect=lambda pid: alive["value"]), patch.object(
            manager, "_proc_pidpath", return_value=None
        ), patch.object(
            manager, "_process_command", return_value=command
        ), patch.object(manager.os, "kill", side_effect=stubborn_kill):
            forced = manager.stop_pill(timeout_sec=0.06)
        self.assertTrue(forced["ok"])
        self.assertTrue(forced["stopped"])
        self.assertTrue(forced["forced"])
        self.assertEqual(signals, [signal.SIGTERM, signal.SIGKILL])
        self.assertFalse(pid_file.exists())

    def test_stop_rejects_invalid_timeout(self):
        for value in (-1, True, "5"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                manager.stop_pill(timeout_sec=value)  # type: ignore[arg-type]

    def test_restart_composes_stop_and_start(self):
        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 12}
        ), patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 34},
        ) as start:
            result = manager.restart_pill(
                server_url="http://127.0.0.1:9999", force_rebuild=True, initially_expanded=True
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["restarted"])
        self.assertEqual(result["pid"], 34)
        self.assertTrue(result["stop"]["stopped"])
        start.assert_called_once_with(
            server_url="http://127.0.0.1:9999",
            force_rebuild=True,
            foreground=False,
            initially_expanded=True,
        )

        with patch.object(
            manager,
            "stop_pill",
            return_value={"ok": False, "refused": True, "reason": "wrong pid"},
        ), patch.object(manager, "start_pill", side_effect=AssertionError("must not start")):
            refused = manager.restart_pill()
        self.assertFalse(refused["ok"])
        self.assertFalse(refused["restarted"])
        self.assertIn("wrong pid", refused["reason"])

    def test_restart_actual_lock_is_reentrant(self):
        def fake_popen(args, **kwargs):
            proc = FakeProcess(6767)
            manager.pid_path().write_text("6767\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(
            manager.subprocess, "Popen", side_effect=fake_popen
        ):
            result = manager.restart_pill()
        self.assertTrue(result["ok"])
        self.assertTrue(result["restarted"])
        self.assertEqual(result["pid"], 6767)

    def test_new_debug_option_validation_and_passthrough(self):
        self.assertEqual(manager._normalize_pill_options(), (None, None, None, None))
        self.assertEqual(
            manager._normalize_pill_options(" deepseek_rw ", "120.5", "codex_ro"),
            ("deepseek", 120.5, "codex", None),
        )
        for bad in ("", "../x", "ghost", "bad id", "a" * 65, "x;rm"):
            with self.subTest(member=bad), self.assertRaises(ValueError):
                manager._normalize_pill_options(selected_member=bad)
            with self.subTest(demo=bad), self.assertRaises(ValueError):
                manager._normalize_pill_options(demo_fly=bad)
            with self.subTest(bubble=bad), self.assertRaises(ValueError):
                manager._normalize_pill_options(demo_bubble=bad)
        for bad in ("abc", "", "nan", "inf", float("nan"), float("inf"),
                    True, 100001, -100001, None):
            if bad is None:
                continue
            with self.subTest(offset=bad), self.assertRaises(ValueError):
                manager._normalize_pill_options(offset=bad)
        self.assertEqual(manager._normalize_pill_options(offset=-120), (None, -120.0, None, None))
        self.assertEqual(
            manager._normalize_pill_options(demo_bubble="claude"),
            (None, None, None, "claude"),
        )
        self.assertEqual(manager._format_offset_arg(120.0), "120")
        self.assertEqual(manager._format_offset_arg(120.5), "120.5")

        created: dict = {}

        def fake_popen(args, **kwargs):
            proc = FakeProcess(5656)
            created["args"] = list(args)
            manager.pid_path().parent.mkdir(parents=True, exist_ok=True)
            manager.pid_path().write_text("5656\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            result = manager.start_pill(
                selected_member="deepseek_rw", offset="-128.5", demo_fly="codex_ro",
                demo_bubble="claude",
            )
        self.assertTrue(result["ok"])
        args = created["args"]
        self.assertEqual(args[args.index("--select-member") + 1], "deepseek")
        self.assertEqual(args[args.index("--offset") + 1], "-128.5")
        self.assertEqual(args[args.index("--demo-fly") + 1], "codex")
        self.assertEqual(args[args.index("--demo-bubble") + 1], "claude")

        with patch.object(
            manager, "pill_status", side_effect=AssertionError("must validate before status")
        ), patch.object(manager.subprocess, "Popen", side_effect=AssertionError("must not spawn")):
            with self.assertRaises(ValueError):
                manager.start_pill(selected_member="ghost")
            with self.assertRaises(ValueError):
                manager.start_pill(offset="not-a-number")
            with self.assertRaises(ValueError):
                manager.restart_pill(demo_fly="ghost")
            with self.assertRaises(ValueError):
                manager.restart_pill(demo_bubble="ghost")

    def test_restart_forwards_new_debug_options_only_when_present(self):
        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 12}
        ), patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 34},
        ) as start:
            result = manager.restart_pill(
                selected_member="deepseek_ro", offset=96, demo_fly="codex", demo_bubble="antigravity"
            )
        self.assertTrue(result["ok"])
        start.assert_called_once_with(
            server_url=manager.DEFAULT_SERVER_URL,
            force_rebuild=False,
            foreground=False,
            initially_expanded=False,
            selected_member="deepseek",
            offset=96.0,
            demo_fly="codex",
            demo_bubble="antigravity",
        )

    def test_demo_bot_validation_and_passthrough(self):
        self.assertEqual(manager._validated_demo_bot("all"), "all")
        self.assertEqual(manager._validated_demo_bot(" deepseek_rw "), "deepseek")
        self.assertEqual(manager._validated_demo_bot("codex_ro"), "codex")
        self.assertEqual(manager._validated_demo_bot("ds"), "deepseek")
        for core in ("antigravity", "agy_worker", "codex", "deepseek", "gemini_pi", "aws_quick", "grok", "doubao", "codebuddy", "claude"):
            with self.subTest(core=core):
                self.assertEqual(manager._validated_demo_bot(core), core)
        for web in ("google_flow", "chatgpt_web"):
            with self.subTest(web=web), self.assertRaises(ValueError):
                manager._validated_demo_bot(web)
        with patch("cowork.config.load_team", side_effect=OSError("broken config")):
            with self.assertRaises(ValueError):
                manager._validated_demo_bot("deepseek")
            with self.assertRaises(ValueError):
                manager._validated_demo_bot("all")
        for malformed in (None, [], {}, {"members": {}}, {"members": {"deepseek": {}}}):
            with self.subTest(malformed=malformed), patch(
                "cowork.config.load_team", return_value=malformed
            ):
                with self.assertRaises(ValueError):
                    manager._validated_demo_bot("deepseek")
                with self.assertRaises(ValueError):
                    manager._validated_demo_bot("all")
        for bad in ("", "../x", "ghost", "bad id", "a" * 65, "x;rm", True, None):
            with self.subTest(demo_bot=bad), self.assertRaises(ValueError):
                manager._validated_demo_bot(bad)
        with patch.object(manager, "stop_pill", return_value={"ok": True}) as stop:
            with self.assertRaises(ValueError):
                manager.restart_pill(demo_bot="google_flow")
            stop.assert_not_called()
        with patch("cowork.config.load_team", side_effect=OSError("broken config")), patch.object(
            manager, "stop_pill", return_value={"ok": True}
        ) as stop:
            with self.assertRaises(ValueError):
                manager.restart_pill(demo_bot="all")
            self.assertEqual(stop.call_count, 0)
        created: dict = {}

        def fake_popen(args, **kwargs):
            proc = FakeProcess(5858)
            created["args"] = list(args)
            manager.pid_path().parent.mkdir(parents=True, exist_ok=True)
            manager.pid_path().write_text("5858\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            result = manager.start_pill(demo_bot="all")
        self.assertTrue(result["ok"])
        args = created["args"]
        self.assertEqual(args[args.index("--demo-bot") + 1], "all")

        with patch.object(
            manager, "pill_status", side_effect=AssertionError("must validate before status")
        ), patch.object(manager.subprocess, "Popen", side_effect=AssertionError("must not spawn")):
            with self.assertRaises(ValueError):
                manager.start_pill(demo_bot="ghost")
            with self.assertRaises(ValueError):
                manager.restart_pill(demo_bot="../x")

        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 12}
        ), patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 34},
        ) as start:
            result = manager.restart_pill(demo_bot="codex_ro")
        self.assertTrue(result["ok"])
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["demo_bot"], "codex")

        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 12}
        ), patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 34},
        ) as start:
            manager.restart_pill(demo_fly="deepseek")
        self.assertNotIn("demo_bot", start.call_args.kwargs)

    def test_edge_validation_and_passthrough(self):
        for edge in ("top", "left", "right"):
            with self.subTest(edge=edge):
                self.assertEqual(manager._validated_edge(edge), edge)
                self.assertEqual(manager._validated_edge(f" {edge} "), edge)
        for bad in ("", "bottom", "TOP", "center", True, None, 0):
            with self.subTest(edge=bad), self.assertRaises(ValueError):
                manager._validated_edge(bad)
        with patch.object(manager, "stop_pill", side_effect=AssertionError("must not stop")):
            with self.assertRaises(ValueError):
                manager.restart_pill(edge="bottom")
        with patch.object(manager, "pill_status", side_effect=AssertionError("must validate first")):
            with self.assertRaises(ValueError):
                manager.start_pill(edge="bottom")
        created: dict = {}

        def fake_popen(args, **kwargs):
            proc = FakeProcess(5959)
            created["args"] = list(args)
            manager.pid_path().parent.mkdir(parents=True, exist_ok=True)
            manager.pid_path().write_text("5959\n", encoding="ascii")
            return proc

        with patch.object(
            manager,
            "pill_status",
            return_value={"ok": True, "running": False, "pid": None, "stale": False},
        ), patch.object(
            manager, "build_pill", return_value={"ok": True, "built": False}
        ), patch.object(manager.subprocess, "Popen", side_effect=fake_popen):
            result = manager.start_pill(edge="left")
        self.assertTrue(result["ok"])
        args = created["args"]
        self.assertEqual(args[args.index("--edge") + 1], "left")

        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 12}
        ) as stop, patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 34},
        ) as start:
            result = manager.restart_pill(edge="right")
        self.assertTrue(result["ok"])
        stop.assert_called_once()
        self.assertEqual(start.call_args.kwargs["edge"], "right")

        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 12}
        ), patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 34},
        ) as start:
            manager.restart_pill(edge=None)
        self.assertNotIn("edge", start.call_args.kwargs)


class PillCliContractTests(PillTestBase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(argv)
        return code, output.getvalue()

    def test_status_json_contract(self):
        code, output = self._run_cli(["pill", "status", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        for key in ("ok", "running", "pid", "binary", "stale", "server_url", "binary_exists"):
            self.assertIn(key, payload)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["running"])
        self.assertTrue(payload["stale"])

    def test_pill_subcommand_flags_map_to_manager(self):
        with patch.object(
            manager,
            "build_pill",
            return_value={"ok": True, "built": True, "rebuilt": True, "binary": "/tmp/x"},
        ) as build:
            code, output = self._run_cli(["pill", "build", "--json", "--force"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["ok"])
        build.assert_called_once_with(force=True)

        with patch.object(
            manager,
            "start_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 44, "server_url": "http://127.0.0.1:8765"},
        ) as start:
            code, _ = self._run_cli([
                "pill", "start", "--json", "--force", "--foreground",
                "--server-url", "http://localhost:9000/", "--expanded",
            ])
        self.assertEqual(code, 0)
        start.assert_called_once_with(
            server_url="http://localhost:9000/",
            force_rebuild=True,
            foreground=True,
            initially_expanded=True,
        )

        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": True, "pid": 44, "forced": False}
        ) as stop:
            code, _ = self._run_cli(["pill", "stop", "--json", "--timeout", "1.5"])
        self.assertEqual(code, 0)
        stop.assert_called_once_with(timeout_sec=1.5)

        with patch.object(
            manager,
            "restart_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 45},
        ) as restart:
            code, _ = self._run_cli([
                "pill", "restart", "--json", "--force", "--expanded",
                "--server-url", "http://127.0.0.1:9001",
            ])
        self.assertEqual(code, 0)
        restart.assert_called_once_with(
            server_url="http://127.0.0.1:9001",
            force_rebuild=True,
            foreground=False,
            initially_expanded=True,
        )

    def test_pill_cli_errors_and_text_output(self):
        with patch.object(manager, "pill_status", side_effect=ValueError("bad path")):
            code, output = self._run_cli(["pill", "status", "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "bad path")
        self.assertIn("hint", payload)

        code, output = self._run_cli(["pill", "bogus", "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])

        with patch.object(
            manager, "stop_pill", return_value={"ok": True, "stopped": False, "pid": None, "forced": False}
        ):
            code, output = self._run_cli(["pill", "stop"])
        self.assertEqual(code, 0)
        self.assertIn("pill stopped=False", output)

        code, output = self._run_cli([
            "pill", "start", "--json", "--server-url", "http://example.com:8765",
        ])
        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertFalse(payload["ok"])
        self.assertIn("本机地址", payload["reason"])

    def test_pill_cli_debug_flags_map_and_reject_invalid(self):
        with patch.object(
            manager,
            "start_pill",
            return_value={
                "ok": True, "running": True, "started": True, "pid": 44,
                "server_url": "http://127.0.0.1:8765",
            },
        ) as start:
            code, _ = self._run_cli([
                "pill", "start", "--json",
                "--select-member", "deepseek", "--offset", "-120.5", "--demo-fly", "codex",
                "--demo-bubble", "antigravity",
            ])
        self.assertEqual(code, 0)
        start.assert_called_once_with(
            server_url="http://127.0.0.1:8765",
            force_rebuild=False,
            foreground=False,
            initially_expanded=False,
            selected_member="deepseek",
            offset="-120.5",
            demo_fly="codex",
            demo_bubble="antigravity",
        )
        with patch.object(
            manager,
            "restart_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 45},
        ) as restart:
            code, _ = self._run_cli([
                "pill", "restart", "--json",
                "--select-member", "gemini_pi", "--offset", "88", "--demo-fly", "antigravity",
                "--demo-bubble", "claude",
            ])
        self.assertEqual(code, 0)
        restart.assert_called_once_with(
            server_url="http://127.0.0.1:8765",
            force_rebuild=False,
            foreground=False,
            initially_expanded=False,
            selected_member="gemini_pi",
            offset="88",
            demo_fly="antigravity",
            demo_bubble="claude",
        )
        code, output = self._run_cli([
            "pill", "start", "--json", "--select-member", "ghost",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])
        code, output = self._run_cli([
            "pill", "start", "--json", "--offset", "not-a-number",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])
        code, output = self._run_cli([
            "pill", "start", "--json", "--demo-bubble", "ghost",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])

    def test_pill_cli_demo_bot_flag(self):
        with patch.object(
            manager,
            "start_pill",
            return_value={
                "ok": True, "running": True, "started": True, "pid": 44,
                "server_url": "http://127.0.0.1:8765",
            },
        ) as start:
            code, _ = self._run_cli(["pill", "start", "--json", "--demo-bot", "all"])
        self.assertEqual(code, 0)
        self.assertEqual(start.call_args.kwargs["demo_bot"], "all")

        with patch.object(
            manager,
            "restart_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 45},
        ) as restart:
            code, _ = self._run_cli(["pill", "restart", "--json", "--demo-bot=codex_ro"])
        self.assertEqual(code, 0)
        self.assertEqual(restart.call_args.kwargs["demo_bot"], "codex_ro")

        with patch.object(
            manager,
            "pill_status",
            side_effect=AssertionError("invalid demo-bot must be rejected before status"),
        ), patch.object(
            manager.subprocess,
            "Popen",
            side_effect=AssertionError("invalid demo-bot must not spawn"),
        ):
            code, output = self._run_cli(["pill", "start", "--json", "--demo-bot", "ghost"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])

    def test_pill_cli_edge_flag_and_prevalidation(self):
        with patch.object(
            manager,
            "start_pill",
            return_value={
                "ok": True, "running": True, "started": True, "pid": 44,
                "server_url": "http://127.0.0.1:8765",
            },
        ) as start:
            code, _ = self._run_cli(["pill", "start", "--json", "--edge", "left"])
        self.assertEqual(code, 0)
        self.assertEqual(start.call_args.kwargs["edge"], "left")

        with patch.object(
            manager,
            "restart_pill",
            return_value={"ok": True, "running": True, "started": True, "pid": 45},
        ) as restart:
            code, _ = self._run_cli(["pill", "restart", "--json", "--edge=right"])
        self.assertEqual(code, 0)
        self.assertEqual(restart.call_args.kwargs["edge"], "right")

        with patch.object(
            manager, "stop_pill", side_effect=AssertionError("invalid edge must not stop")
        ), patch.object(
            manager, "pill_status", side_effect=AssertionError("invalid edge must validate first")
        ), patch.object(
            manager.subprocess, "Popen", side_effect=AssertionError("invalid edge must not spawn")
        ):
            for command in ("start", "restart"):
                with self.subTest(command=command):
                    code, output = self._run_cli(
                        ["pill", command, "--json", "--edge", "bottom"]
                    )
                    self.assertEqual(code, 1)
                    self.assertFalse(json.loads(output)["ok"])

    def test_help_guide_and_feature_map_sync(self):
        self.assertIn("pill {start,stop,status,restart,build,autostart}", cli._COWORK_EPILOG)
        self.assertIn("--edge top|left|right", cli._COWORK_EPILOG)
        guide = json.loads((ROOT / "config" / "guide.json").read_text(encoding="utf-8"))
        self.assertTrue(any("manage.py pill" in line for line in guide["commands"]))
        feature_map = (ROOT / "references" / "feature-map.md").read_text(encoding="utf-8")
        self.assertIn("manage.py pill", feature_map)
        self.assertIn("CoWorkPill.swift", feature_map)


class PillSwiftSourceTests(unittest.TestCase):
    def setUp(self):
        self.source_path = ROOT / "src" / "cowork" / "pill" / "CoWorkPill.swift"
        self.source = self.source_path.read_text(encoding="utf-8")

    def test_source_uses_only_system_frameworks_and_no_launch_agent(self):
        imports = set(re.findall(r"^import\s+([A-Za-z0-9_]+)", self.source, flags=re.M))
        self.assertEqual(imports, {"AppKit", "SwiftUI", "Foundation", "Darwin"})
        self.assertNotIn("LaunchAgents", self.source)
        self.assertNotIn("launchctl", self.source)
        # Only explicit autostart helpers in manager.py touch LaunchAgents; start/build never do.
        manager_source = (ROOT / "src" / "cowork" / "pill" / "manager.py").read_text(encoding="utf-8")
        before_autostart = manager_source.split("AUTOSTART_LABEL", 1)[0]
        self.assertNotIn("LaunchAgents", before_autostart)
        self.assertNotIn("launchctl", before_autostart)

    def test_window_notch_positioning_and_interaction_contract(self):
        required = (
            ".accessory",
            ".nonactivatingPanel",
            "canBecomeKey: Bool { false }",
            "canBecomeMain: Bool { false }",
            "CGWindowLevelForKey(.statusWindow)",
            ".canJoinAllSpaces",
            ".fullScreenAuxiliary",
            ".stationary",
            ".ignoresCycle",
            "visible.maxY - PillMetrics.topEdgeMargin",
            "frameMaxY - total.height",
            "hasShadow = true",
            "didChangeScreenParametersNotification",
            "addGlobalMonitorForEvents",
            "NSWorkspace.shared.open",
            "/api/stream",
            "/api/overview",
            "/api/resume",
            "/dashboard",
            "Origin",
            "DispatchSource.makeSignalSource",
            "SIGTERM",
            "SIGINT",
            "--server-url",
            "--pid-file",
            "--expanded",
            "Co-Work · 待命",
            "打开完整看板",
            "退出",
            "接管 ↗",
            "monospacedDigit()",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        self.assertNotIn("实时事件脉搏 · live.log", self.source)

    def test_review_r1_sse_url_drag_and_manager_contracts(self):
        swift_required = (
            "for try await byte in bytes",
            "0x0A",
            "0x0D",
            "lineBuffer",
            "maxEventBytes",
            "4 * 1024 * 1024",
            "URLComponents",
            "PillURLPolicy",
            "allowedHosts",
            "components.host?.lowercased()",
            "components.user == nil",
            "components.password == nil",
            "components.query == nil",
            "components.fragment == nil",
            "1...65535",
            "FileHandle.standardError",
            "exit(2)",
            "NSEvent.mouseLocation.x",
            "NSEvent.mouseLocation.y",
            "dragStartMouseX",
            "dragStartMouseY",
        )
        for token in swift_required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        for forbidden in (
            "bytes.lines",
            "value.translation.width",
            "Color.black.opacity(0.38)",
            "shadowPadding: CGFloat = 18",
            "DragGesture",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)

        manager_source = (ROOT / "src" / "cowork" / "pill" / "manager.py").read_text(encoding="utf-8")
        manager_required = (
            "proc_pidpath",
            "ctypes",
            "fcntl.flock",
            "O_NOFOLLOW",
            "cowork-pill.lock",
            "proc.wait(timeout=1.0)",
            "str(binary_path())",
            "_build_pill_unlocked",
            "_start_pill_unlocked",
            "_stop_pill_unlocked",
        )
        for token in manager_required:
            with self.subTest(manager_token=token):
                self.assertIn(token, manager_source)
        self.assertNotIn('partition(" --")', manager_source)

    def test_v4_minimal_visual_system_and_shell_contract(self):
        required = (
            "enum PillTheme",
            "static let surface = Color.black",
            "static let surfaceFill = Color.black",
            "static let hairline = Color.white.opacity(0.14)",
            "static let meterTrack = Color.white.opacity(0.14)",
            "static let divider = Color.white.opacity(0.10)",
            "static let track = Color.white.opacity(0.12)",
            "245.0 / 255.0",
            "152.0 / 255.0",
            "110.0 / 255.0",
            "61.0 / 255.0",
            "220.0 / 255.0",
            "132.0 / 255.0",
            "96.0 / 255.0",
            "165.0 / 255.0",
            "collapsedHeight: CGFloat = 42",
            "collapsedCornerRadius: CGFloat = 21",
            "expandedCornerRadius: CGFloat = 22",
            "circleSize: CGFloat = 28",
            "logoSize: CGFloat = 15.5",
            "circleSpacing: CGFloat = 10",
            "verticalCircleSpacing: CGFloat = 12",
            "quotaRingWidth: CGFloat = 1.5",
            "memberCardWidth: CGFloat = 372",
            "allCardWidth: CGFloat = 396",
            "bubbleHeight: CGFloat = 26",
            "bubbleCornerRadius: CGFloat = 13",
            "enum HUDArtworkCache",
            "lineWidth: PillMetrics.quotaRingWidth",
            "dash: [2.4, 2.4]",
            "ActiveBreathingRingView",
            "0.5 + 0.5 * sin(t * 1.65)",
            "func formatCompactDuration(",
            "func runDurationAndAgeText(",
            'Image(systemName: "crown.fill")',
            ".font(.system(size: 5.5, weight: .semibold))",
            "crownGold.opacity(0.95)",
            "timerSegmentWidth",
            '"antigravity", "agy_worker", "aws_quick", "claude", "codebuddy", "codex", "deepseek", "doubao", "gemini_pi", "grok"',
            "GeminiStarShape",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        self.assertGreaterEqual(self.source.count("PillTheme.surfaceFill"), 5)
        self.assertGreaterEqual(self.source.count("strokeBorder(PillTheme.hairline, lineWidth: 1)"), 3)
        for forbidden in (
            "memberGradient",
            "top specular arc",
            "RadialGradient",
            "PillTheme.purple",
            "PillTheme.cyan",
            "PillTheme.orange",
            "PillTheme.champagne",
            "coworkButtonWidth",
            'Text("Co-Work")',
            "PillButtonStyle",
            "statusPill",
            "workspace-write",
            "read-only",
            'Image(systemName: "sparkle")',
            "SparkleParticle",
            "glowColor",
            "Color.black.opacity(0.45)",
            "Color.black.opacity(0.38)",
            "shadowPadding: CGFloat = 18",
            "DragGesture",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)

    def test_v4_three_edge_dock_drag_and_cli_contract(self):
        swift_required = (
            "enum DockEdge: String, CaseIterable, Sendable",
            "case top",
            "case left",
            "case right",
            "var isVertical: Bool { self != .top }",
            "dockEdgeOverride",
            "cowork.pill.dockEdge",
            "cowork.pill.edgeFraction",
            "UserDefaults.standard.set",
            "func setDockState(",
            "func setDockEdge(",
            "override func sendEvent(_ event: NSEvent)",
            ".leftMouseDown",
            ".leftMouseDragged",
            ".leftMouseUp",
            "dragThreshold: CGFloat = 6",
            "NSCursor.closedHand.push()",
            "NSCursor.pop()",
            "hypot(deltaX, deltaY)",
            "finishDragWithSnap",
            "distanceTop",
            "distanceLeft",
            "distanceRight",
            "magnetSpringThreshold",
            "贴顶部横排",
            "贴左侧竖排",
            "贴右侧竖排",
            "顶部居中",
            "静默模式",
            "打开完整看板",
            "NSMenu",
            "popUpContextMenu",
            "rightMouseDown",
            "--edge",
            "--offset",
            "parseEdge",
            "expandedCardOrigin",
            "popupOrigin",
            "sidePopupGap",
            "barOrigin",
            "func barRect(",
            "edge: edge",
            "barOrigin: barOrigin",
        )
        for token in swift_required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        for forbidden in (
            "preferredHorizontalOffset",
            "cowork.pill.horizontalOffset",
            "offsetDefaultsKey",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)
        manager_source = (ROOT / "src" / "cowork" / "pill" / "manager.py").read_text(encoding="utf-8")
        for token in ("_validated_edge", "--edge", "edge_value", "--edge", "edge=edge"):
            with self.subTest(manager_token=token):
                self.assertIn(token, manager_source)
        cli_source = (ROOT / "src" / "cowork" / "cli.py").read_text(encoding="utf-8")
        for token in ("--edge", 'start_kwargs["edge"]', 'restart_kwargs["edge"]', "[--edge top|left|right]"):
            with self.subTest(cli_token=token):
                self.assertIn(token, cli_source)

    def test_v4_origami_minimal_line_art_and_bot_contract(self):
        required = (
            "OrigamiPlaneShape",
            "static let envelopeVertices",
            "static let planeVertices",
            "CGPoint(x: 6, y: 20)",
            "CGPoint(x: 94, y: 80)",
            "CGPoint(x: 10, y: 16)",
            "CGPoint(x: 96, y: 50)",
            "CGPoint(x: 10, y: 84)",
            "CGPoint(x: 28, y: 50)",
            "OrigamiFlapShape",
            "OrigamiPlaneDetailShape",
            "M28 50 L96 50",
            "scaleY: -1",
            "flapOpen",
            "OrigamiFlightRoute",
            "static let segmentCount = 64",
            "binary search",
            "static func unwrap",
            "func unwrappedAngle",
            "func trailPath",
            "edge: DockEdge = .top",
            "OrigamiFlightTiming",
            "static let pack: Double = 0.40",
            "static let fold: Double = 0.46",
            "static let fly: Double = 1.35",
            "static let unfold: Double = 0.44",
            "static let deliver: Double = 0.44",
            "static let fall: Double = 0.65",
            "static let heartbeatPeriod: Double = 10.0",
            "OrigamiFlightStageView",
            "Color.black.opacity(0.84)",
            "dash: [2.0, 4.0]",
            "lineWidth: 1.25",
            "lineWidth: 1.0",
            "lineWidth: 0.8",
            "beginDrag()",
            "endDrag()",
            "hoverSuppressedUntil",
            "BotSignView",
            "BotSignSpec",
            "static let cross",
            "static let hourglass",
            "static let ellipsis",
            "static let exclamation",
            "MemberBotState",
            "case working",
            "case celebrating",
            "case error",
            "celebratingDuration: Double = 2.8",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        for forbidden in ("SparkleParticle", 'Image(systemName: "sparkle")', "glowColor"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)

    def test_v4_hud_panels_peek_chart_sessions_and_footer_contract(self):
        required = (
            "AgentPeekView",
            "SpeechBubbleView",
            "SpeechBubbleShape",
            "InsettableShape",
            "bubbleLifetime: Double = 4.0",
            "setBubbleHovered",
            "pauseBubbleTimers",
            "resumeBubbleTimers",
            "bubblePointerHeight: CGFloat = 0",
            "bubblePointerWidth: CGFloat = 0",
            "正常",
            "缓存",
            "冷却",
            "剩余",
            "已停用",
            "TokenBarChartView",
            "ChartHoverTrackingView",
            "ChartHoverOverlay",
            "bringTerminalToFront",
            "openTaskDeliverable(taskId:",
            "postSystemNotification(",
            "unreadCompletedMembers",
            '"看卡"',
            '"可用 · 无探针"',
            '"Tokens"',
            "24h ·",
            "formatTokenReading",
            "zeroBarHeight: CGFloat = 1.5",
            "accentSoft",
            "tokenBarsHeight: CGFloat = 42",
            "teamTokenBarsHeight: CGFloat = 42",
            "ModelUsageRow",
            "额度状态",
            "缓存命中",
            "冷却恢复",
            "净入",
            "frame(height: 4)",
            "接管 ↗",
            "MinimalIconButton",
            "chart.bar.xaxis",
            "团队总览",
            "退出",
            "sessionRowHeight: CGFloat = 42",
            "var model: String?",
            "var effort: String?",
            "runModelEffortParts",
            "runModelEffortCompactTag",
            "runEffortColor",
            "allExpandedUnclampedHeight",
            "ScrollView(.vertical, showsIndicators: false)",
            ".frame(maxHeight: .infinity, alignment: .top)",
            "memberCardWidth: CGFloat = 372",
            "allCardWidth: CGFloat = 396",
            "maxExpandedHeight",
            "PillToastOverlay",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        for forbidden in ("退出胶囊", "查看全部", "派单记录", "打开完整看板"):
            if forbidden == "打开完整看板":
                # Right-click menu keeps the exact menu command; no solid footer button remains.
                self.assertNotIn("PillButtonStyle", self.source)
                continue
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)

    def test_model_logo_vector_contract(self):
        required = (
            "enum HUDArtworkCache",
            "Image(nsImage: artwork)",
            ".interpolation(.high)",
            "rect.fill(using: .sourceAtop)",
            "struct GeminiStarShape: Shape, Sendable",
            "struct ModelLogoView: View",
            "0x4285F4",
            "0x8B7CF6",
            "0xD96570",
            "FillStyle(eoFill: false)",
            "Text(fallbackBadge)",
            ".saturation(isPaused ? 0.35 : 1.0)",
            ".opacity(isPaused ? 0.45 : 1.0)",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, self.source)
        self.assertNotIn("Text(badge)", self.source)
        self.assertNotIn("SVGPathParser", self.source)
        self.assertGreaterEqual(self.source.count("ModelLogoView("), 3)
        assets_dir = ROOT / "src" / "cowork" / "pill" / "assets"
        self.assertIn("fixedSortKey(for:", self.source)
        self.assertNotIn("memberOrderCategory(", self.source)
        for png in ("antigravity.png", "agy_worker.png", "chatgpt.png", "deepseek.png", "aws_quick.png", "grok.png", "doubao.png", "codebuddy.png", "claude.png"):
            self.assertTrue((assets_dir / png).is_file(), f"missing asset {png}")

    def test_swift_typecheck_when_toolchain_available(self):
        swiftc = shutil.which("swiftc")
        if not swiftc and Path("/usr/bin/swiftc").is_file():
            swiftc = "/usr/bin/swiftc"
        if not swiftc:
            return
        cache_root = ROOT / "state"
        cache_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(cache_root)) as cache_dir:
            proc = subprocess.run(
                [
                    swiftc,
                    "-module-cache-path",
                    cache_dir,
                    "-typecheck",
                    "-parse-as-library",
                    "-warnings-as-errors",
                    "-swift-version",
                    "6",
                    str(self.source_path),
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stderr.strip(), "", f"swiftc emitted warnings: {proc.stderr}")

    def test_r2_idle_expanded_and_member_detail_skip_periodic_timeline(self):
        source = self.source
        expanded_start = source.index("struct ExpandedPillView: View")
        expanded_end = source.index("// MARK: - Member detail view", expanded_start)
        expanded = source[expanded_start:expanded_end]
        detail_start = source.index("struct MemberDetailView: View")
        detail_end = source.index("struct ModelUsageRow: View", detail_start)
        detail = source[detail_start:detail_end]
        guard = "if !model.activeRuns.isEmpty || model.hasCooldownMembers"
        periodic = "TimelineView(.periodic(from: Date(), by: 1.0))"
        for name, block in (("ExpandedPillView", expanded), ("MemberDetailView", detail)):
            with self.subTest(view=name):
                self.assertIn(guard, block)
                self.assertIn(periodic, block)
                guard_pos = block.index(guard)
                timeline_pos = block.index(periodic)
                self.assertLess(guard_pos, timeline_pos)
                self.assertIn("} else {", block[timeline_pos:])
                self.assertIn("(now: Date())", block[timeline_pos:])
        self.assertEqual(source.count(periodic), 3)
        for forbidden in (
            "var body: some View {\n        TimelineView(.periodic",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)
        manager_source = (ROOT / "src" / "cowork" / "pill" / "manager.py").read_text(encoding="utf-8")
        self.assertIn(
            '"antigravity", "agy_worker", "codex", "deepseek", "gemini_pi", "aws_quick", "grok", "doubao", "codebuddy", "claude",',
            manager_source,
        )
        swift_whitelist = (
            '"all", "antigravity", "agy_worker", "codex", "deepseek", "gemini_pi", "aws_quick", "grok", "doubao", "codebuddy", "claude"'
        )
        self.assertIn(swift_whitelist, self.source)

    def test_expand_toggle_has_no_panel_fighting_spring_animation(self):
        self.assertNotIn("withAnimation(", self.source)
        for token in (
            "final class PillHostingView: NSHostingView<PillRootView>",
            "override func acceptsFirstMouse(for event: NSEvent?) -> Bool",
            "override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect",
            "hosting.sizingOptions = []",
            "transaction.disablesAnimations = true",
            "hosting.layoutSubtreeIfNeeded()",
            "setClampedBarOrigin(",
            "clampedBarSize",
            "previousBarSize",
            "panel.acceptsMouseMovedEvents = true",
            "func memberID(atBarPoint",
            "expandedDragThreshold: CGFloat = 14",
            "barMemberHitProvider",
            "onBarClick",
            "NSTrackingArea",
            "expandedCardRect",
            "barHoveredMemberID",
            "pressedMemberID",
            "func displayRunsForMember(",
            "func displayTeamRuns(",
            "func runStatusLabel(",
            "func quotaRingColor(",
            "private var isDepleted: Bool",
            '"任务状态"',
            '"任务动态"',
            ".animation(nil, value: barOrigin)",
            ".animation(nil, value: visual)",
            "dash: [4, 3]",
        ):
            with self.subTest(token=token):
                self.assertIn(token, self.source)

    def test_swift_release_compile_zero_warnings(self):
        swiftc = shutil.which("swiftc")
        if not swiftc and Path("/usr/bin/swiftc").is_file():
            swiftc = "/usr/bin/swiftc"
        if not swiftc:
            return
        cache_root = ROOT / "state"
        cache_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(cache_root)) as cache_dir:
            binary = Path(cache_dir) / "cowork-pill-v2-check"
            proc = subprocess.run(
                [
                    swiftc,
                    "-module-cache-path",
                    cache_dir,
                    "-parse-as-library",
                    "-O",
                    "-warnings-as-errors",
                    "-swift-version",
                    "6",
                    "-framework",
                    "AppKit",
                    "-framework",
                    "SwiftUI",
                    "-o",
                    str(binary),
                    str(self.source_path),
                ],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertEqual(proc.stderr.strip(), "", f"swiftc emitted warnings: {proc.stderr}")
            self.assertTrue(binary.is_file())

    def test_expanded_pill_overflow_scroll_protection_bounds(self):
        def metric(name: str) -> float:
            match = re.search(rf"static let {name}:\s*CGFloat\s*=\s*([0-9.]+)", self.source)
            self.assertIsNotNone(match, f"missing PillMetrics.{name}")
            return float(match.group(1))

        header_h = metric("headerHeight")
        team_row_h = metric("teamRowHeight")
        session_row_h = metric("sessionRowHeight")
        chart_h = metric("teamTokenChartHeight")
        footer_h = metric("footerHeight")
        max_h = metric("maxExpandedHeight")
        self.assertEqual(session_row_h, 42.0)

        def unclamped(member_count: int, active_run_count: int) -> float:
            height = header_h + 1 + (16 + max(1, member_count) * team_row_h)
            if active_run_count > 0:
                height += 1 + (38 + min(3, active_run_count) * session_row_h)
            height += 1 + chart_h + 1 + footer_h
            return height

        for count in (12, 13):
            with self.subTest(member_count=count):
                raw_h = unclamped(count, 3)
                self.assertGreater(raw_h, max_h)
                self.assertEqual(min(max_h, raw_h), max_h)

    def test_pill_autostart_install_status_and_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            agents_dir = Path(tmp) / "LaunchAgents"
            st0 = manager.autostart_status(launch_agents_dir=agents_dir)
            self.assertTrue(st0["ok"])
            self.assertFalse(st0["enabled"])

            ins = manager.install_autostart(
                server_url="http://127.0.0.1:8765",
                edge="top",
                launch_agents_dir=agents_dir,
                register_launchctl=False,
            )
            self.assertTrue(ins["ok"])
            self.assertTrue(ins["enabled"])
            self.assertEqual(ins["label"], manager.AUTOSTART_LABEL)
            self.assertTrue(Path(ins["plist"]).is_file())

            st1 = manager.autostart_status(launch_agents_dir=agents_dir)
            self.assertTrue(st1["enabled"])
            self.assertTrue(st1["run_at_load"])
            self.assertFalse(st1["keep_alive"])
            self.assertIn("pill", st1["program_arguments"])
            self.assertIn("start", st1["program_arguments"])

            un = manager.uninstall_autostart(
                launch_agents_dir=agents_dir,
                register_launchctl=False,
            )
            self.assertTrue(un["ok"])
            self.assertFalse(un["enabled"])
            self.assertTrue(un["removed"])
            self.assertFalse(Path(ins["plist"]).is_file())


if __name__ == "__main__":
    unittest.main()
