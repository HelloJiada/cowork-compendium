"""Dashboard contracts against a private ledger, monitor and session registry."""

import asyncio
import copy
import contextlib
from datetime import datetime, timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cowork import budget, cli, config, dashboard, monitor, pm, quota, sessions, terminal


async def asgi_request(app, method, path, headers, body):
    """Call the installed MCP app directly when the SDK has no httpx extra."""
    messages = []
    received = False
    if "?" in path:
        route_path, raw_query = path.split("?", 1)
    else:
        route_path, raw_query = path, ""

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": method, "path": route_path, "scheme": "http", "http_version": "1.1",
        "query_string": raw_query.encode("utf-8"), "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 1234),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }, receive, send)
    start, *parts = messages
    return start["status"], dict(start["headers"]), b"".join(m["body"] for m in parts)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.logs = self.root / "monitor"
        self.logs.mkdir()
        self.brief = self.root / "tasks/demo/brief.md"
        self.brief.parent.mkdir(parents=True)
        self.brief.write_text("# demo\n任务说明", encoding="utf-8")
        for guard in (
            patch.dict(os.environ, {
                "COWORK_USAGE_FILE": str(self.root / "ledger.jsonl"),
                "COWORK_MONITOR_DIR": str(self.logs),
                "COWORK_QUOTA_FILE": str(self.root / "quota_cooldowns.json"),
                "COWORK_SESSIONS_FILE": str(self.root / "sessions.json"),
                "COWORK_TASK_SESSIONS_FILE": str(self.root / "task_sessions.json"),
                "COWORK_MCP_PID_FILE": str(self.root / "offline.pid"),
                "COWORK_ANTIGRAVITY_BRAIN_DIR": str(self.root / "empty-brain"),
            }),
            patch.object(pm, "ROOT", self.root),
            patch.object(dashboard.provider_quota, "get_cached_quotas", return_value={}),
            patch.object(terminal, "open_new_terminal", side_effect=AssertionError("unexpected Terminal")),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        os.environ.pop("COWORK_ACTIVE_PM", None)
        self.attempt = budget.begin_dispatch(task_id="demo", member="codex", task_kind="code")
        budget.finish_dispatch(self.attempt, usage={"input_tokens": 20, "cached_input_tokens": 8,
                                                    "output_tokens": 5})
        budget.record_acceptance(member="codex", task_kind="code", task_id="demo",
                                 attempt_id=self.attempt, reviewer="deepseek", outcome="failed", reason="补测")
        sessions.record_task_session("demo", member="codex_rw", worker_member="codex", protocol="codex",
                                     session_id="demo-session-1", cwd=str(self.root), status="completed")

    def test_overview_and_detail(self):
        (self.logs / "live.log").write_text("首行\n进度\n结束\n", encoding="utf-8")
        (self.logs / "runs.json").write_text(json.dumps([{
            "attempt_id": self.attempt, "task_id": "demo", "status": "completed",
            "usage": {"inputTokens": 12, "cacheReadTokens": 8},
        }]))
        data = dashboard.build_overview_payload(day=budget.today(), runs_limit=1, live_lines=2)
        self.assertTrue(data["ok"] and data["generated_at"])
        self.assertEqual(data["active_pm"], cli.status()["pm"])
        self.assertEqual({m["id"] for m in data["members"]}, set(config.load_team()["members"]))
        self.assertEqual(data["runs"][0]["tokens"]["input_tokens"], 20)
        self.assertEqual(data["live_tail"], ["进度", "结束"])
        self.assertEqual(data["board"][0]["status"], "rework")
        self.assertEqual(data["report"]["cache_hit_ratio"], 0.4)
        self.assertEqual(data["budget"]["totals"]["calls"], 1)
        json.dumps(data)
        budget.begin_dispatch(task_id="other", member="deepseek", task_kind="code")
        detail = dashboard.build_task_detail_payload("demo")
        self.assertEqual(detail["brief"], self.brief.read_text(encoding="utf-8"))
        self.assertIn(self.attempt, detail["thread"])
        self.assertEqual([a["attempt_id"] for a in detail["attempts"]], [self.attempt])
        self.assertEqual(detail["acceptances"][0]["reason"], "补测")
        self.assertTrue(detail["resume"]["dry_run"])
        self.assertIsNone(dashboard.build_task_detail_payload("other")["resume"])
        json.dumps(detail)

    def _team_with_budget(self, **budget_cfg):
        team = copy.deepcopy(config.load_team())
        for cfg in team["members"].values():
            cfg.pop("quota_status", None)
            cfg.pop("quota_note", None)
        team["budget"] = budget_cfg
        return team

    def test_member_incremental_fields_and_today_stats(self):
        data = dashboard.build_overview_payload(day=budget.today())
        members = {member["id"]: member for member in data["members"]}
        self.assertEqual(set(members), set(config.load_team()["members"]))
        legacy_keys = ("id", "name", "family", "paused", "paused_reason", "cooldown")
        for member in members.values():
            for key in legacy_keys:
                self.assertIn(key, member)
            self.assertIsInstance(member["is_pm"], bool)
            self.assertEqual(set(member["today"]), {
                "calls", "input_tokens", "cached_input_tokens",
                "uncached_input_tokens", "output_tokens", "cache_hit_ratio", "pass_rate",
            })
            self.assertEqual(set(member["quota"]), {
                "state", "remaining_ratio", "cap_dimension", "used", "cap",
                "cooldown_reset_at", "cooldown_recorded_at", "cooldown_reason",
            })
        # Without an active claimed session, no static PM fallback is assumed.
        self.assertIsNone(data["active_pm"])
        self.assertEqual(sum(1 for member in members.values() if member["is_pm"]), 0)
        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "antigravity"}):
            data_pm = dashboard.build_overview_payload(day=budget.today())
            members_pm = {member["id"]: member for member in data_pm["members"]}
            self.assertEqual(sum(1 for member in members_pm.values() if member["is_pm"]), 1)
            self.assertTrue(members_pm["antigravity"]["is_pm"])
        codex = members["codex"]
        self.assertEqual(codex["today"], {
            "calls": 1, "input_tokens": 20, "cached_input_tokens": 8,
            "uncached_input_tokens": 12, "output_tokens": 5,
            "cache_hit_ratio": 0.4, "pass_rate": 0.0,
        })
        team_paused = copy.deepcopy(config.load_team())
        team_paused["members"]["claude"]["paused"] = True
        team_paused["members"]["claude"]["paused_reason"] = "测试停用"
        with patch.object(config, "load_team", return_value=team_paused):
            data = dashboard.build_overview_payload(day=budget.today())
            members = {member["id"]: member for member in data["members"]}
            deepseek = members["deepseek"]
            self.assertEqual(deepseek["today"]["calls"], 0)
            self.assertEqual(deepseek["today"]["input_tokens"], 0)
            self.assertIsNone(deepseek["today"]["cache_hit_ratio"])
            self.assertIsNone(deepseek["today"]["pass_rate"])
            self.assertEqual(members["gemini_pi"]["quota"], {
                "state": "available", "remaining_ratio": 1.0, "cap_dimension": None,
                "used": None, "cap": None, "cooldown_reset_at": None,
                "cooldown_recorded_at": None, "cooldown_reason": None,
            })
            self.assertEqual(members["claude"]["quota"], {
                "state": "paused", "remaining_ratio": 0.0, "cap_dimension": None,
                "used": None, "cap": None, "cooldown_reset_at": None,
                "cooldown_recorded_at": None, "cooldown_reason": None,
            })
        json.dumps(data)

    def test_member_quota_budget_states_and_global_isolation(self):
        cases = (
            ({"member_daily_calls": {"codex": 2}}, "available", 0.5, "calls", 1, 2),
            ({"member_daily_input_tokens": {"codex": 30}}, "warn", 10 / 30,
             "input_tokens", 20, 30),
            ({"member_daily_input_tokens": {"codex": 25}}, "low", 0.2,
             "input_tokens", 20, 25),
            ({"member_daily_input_tokens": {"codex": 20}}, "exhausted", 0.0,
             "input_tokens", 20, 20),
            ({"member_daily_calls": {"codex": 10},
              "member_daily_output_tokens": {"codex": 5}}, "exhausted", 0.0,
             "output_tokens", 5, 5),
            ({"daily_calls": 1}, "available", 1.0, None, None, None),
        )
        for budget_cfg, state, ratio, dimension, used, cap in cases:
            with self.subTest(budget=budget_cfg), patch.object(
                config, "load_team", return_value=self._team_with_budget(**budget_cfg)
            ):
                data = dashboard.build_overview_payload(day=budget.today())
                codex = next(m for m in data["members"] if m["id"] == "codex")
                self.assertEqual(codex["quota"]["state"], state)
                self.assertAlmostEqual(codex["quota"]["remaining_ratio"], ratio)
                self.assertEqual(codex["quota"]["cap_dimension"], dimension)
                self.assertEqual(codex["quota"]["used"], used)
                self.assertEqual(codex["quota"]["cap"], cap)
                self.assertIsNone(codex["quota"]["cooldown_reset_at"])
                self.assertIsNone(codex["quota"]["cooldown_recorded_at"])
                self.assertIsNone(codex["quota"]["cooldown_reason"])
                other = next(m for m in data["members"] if m["id"] == "deepseek")
                self.assertEqual(other["quota"]["state"], "available")
                self.assertEqual(other["quota"]["remaining_ratio"], 1.0)

    def test_member_quota_cooldown_and_paused_priority(self):
        team_paused = copy.deepcopy(config.load_team())
        team_paused["members"]["claude"]["paused"] = True
        team_paused["members"]["claude"]["paused_reason"] = "测试停用"
        reset_at = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
        quota.set_cooldown("codex", reset_at, reason="额度耗尽")
        quota.set_cooldown("claude", reset_at, reason="不应覆盖停用")
        with patch.object(config, "load_team", return_value=team_paused):
            data = dashboard.build_overview_payload(day=budget.today())
        members = {member["id"]: member for member in data["members"]}
        codex_quota = members["codex"]["quota"]
        self.assertEqual(codex_quota["state"], "cooldown")
        self.assertEqual(codex_quota["remaining_ratio"], 0.0)
        self.assertEqual(codex_quota["cap_dimension"], "cooldown")
        self.assertIsNone(codex_quota["used"])
        self.assertIsNone(codex_quota["cap"])
        self.assertEqual(codex_quota["cooldown_reset_at"], members["codex"]["cooldown"]["reset_at"])
        self.assertIsNotNone(codex_quota["cooldown_recorded_at"])
        self.assertEqual(codex_quota["cooldown_reason"], "额度耗尽")
        self.assertEqual(members["claude"]["quota"]["state"], "paused")
        self.assertIsNone(members["claude"]["quota"]["cooldown_reset_at"])

    def test_member_quota_low_warning_from_config_and_dynamic_state(self):
        # Production config/team.json does not hardcode static low quota on codex.
        data = dashboard.build_overview_payload(day=budget.today())
        members = {member["id"]: member for member in data["members"]}
        self.assertEqual(members["codex"]["quota"]["state"], "available")
        self.assertIsNone(members["codex"]["low_quota"])
        self.assertEqual(members["grok"]["quota"]["state"], "available")
        self.assertIsNone(members["grok"]["low_quota"])

        # Static config low quota -> Pill/dashboard get state='low' with source='config'.
        static_low_team = copy.deepcopy(config.load_team())
        static_low_team["members"]["codex"]["quota_status"] = "low"
        static_low_team["members"]["codex"]["quota_note"] = "临时额度偏紧"
        with patch.object(dashboard.config, "load_team", return_value=static_low_team):
            data_cfg = dashboard.build_overview_payload(day=budget.today())
            members_cfg = {member["id"]: member for member in data_cfg["members"]}
            self.assertEqual(members_cfg["codex"]["quota"]["state"], "low")
            self.assertAlmostEqual(members_cfg["codex"]["quota"]["remaining_ratio"], 0.2)
            self.assertIsNone(members_cfg["codex"]["quota"]["cooldown_reset_at"])
            self.assertEqual(members_cfg["codex"]["low_quota"]["source"], "config")
            self.assertEqual(members_cfg["codex"]["availability"]["state"], "low_quota")
            self.assertTrue(members_cfg["codex"]["availability"]["available"])

        # Dynamic low_quota updates overview, availability, and SSE signature; clear restores available.
        sig_before = dashboard._signature()
        reset_at = (datetime.now().astimezone() + timedelta(hours=2)).isoformat(timespec="seconds")
        quota.set_low_quota("grok", "Free 档剩余不多", reset_at=reset_at)
        sig_after = dashboard._signature()
        self.assertNotEqual(sig_before, sig_after)
        data_dyn = dashboard.build_overview_payload(day=budget.today())
        grok = next(m for m in data_dyn["members"] if m["id"] == "grok")
        self.assertEqual(grok["quota"]["state"], "low")
        self.assertAlmostEqual(grok["quota"]["remaining_ratio"], 0.2)
        self.assertEqual(grok["low_quota"]["source"], "dynamic")
        self.assertEqual(grok["low_quota"]["reset_at"], reset_at)
        self.assertEqual(grok["availability"]["available_at"], reset_at)

        # Precedence: cooldown overrides low_quota; clear_low_quota restores grok to available.
        quota.set_cooldown("codex", reset_at, reason="已撞限")
        quota.clear_low_quota("grok")
        data_final = dashboard.build_overview_payload(day=budget.today())
        by_id = {m["id"]: m for m in data_final["members"]}
        self.assertEqual(by_id["codex"]["quota"]["state"], "cooldown")
        self.assertEqual(by_id["grok"]["quota"]["state"], "available")

    def test_bad_task_ids_and_symlinks(self):
        for value in ("../x", "a/b", ".", "", None, "a"*161):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dashboard.build_task_detail_payload(value)
        self.brief.rename(self.root / "outside")
        self.brief.symlink_to(self.root / "outside")
        result = dashboard.build_task_detail_payload("demo")
        self.assertIsNone(result["brief"])
        self.assertIsNone(result["thread"])

    def test_local_only(self):
        for host in ("127.0.0.1", "localhost:8765", "[::1]:1234"):
            dashboard.validate_local_write_request({"Host": host})
            dashboard.validate_local_write_request({
                "host": host, "origin": "http://" + host, "Sec-Fetch-Site": "same-origin",
            })
        for fields in ({}, {"Host": "localhost.evil"}, {"Host": "localhost:65536"},
                       {"Host": "127.0.0.1", "Origin": "https://evil.example"},
                       {"Host": "localhost", "Origin": "http://evil@localhost"},
                       {"Host": "localhost", "Origin": "null"},
                       {"Host": "localhost", "Sec-Fetch-Site": "cross-site"},
                       {"Host": "localhost", "Sec-Fetch-Site": "same-site"}):
            with self.subTest(fields=fields), self.assertRaises(PermissionError):
                dashboard.validate_local_write_request(fields)

    def test_http_routes(self):
        from cowork.mcp_server import mcp
        app = mcp.streamable_http_app()
        client = None
        if importlib.util.find_spec("httpx"):
            from starlette.testclient import TestClient
            client = TestClient(app, base_url="http://127.0.0.1:8765")
            self.addCleanup(client.close)

        def request(path, expected=200, body=None, **extra):
            method = "GET" if body is None else "POST"
            raw = b"" if body is None else json.dumps(body).encode()
            headers = {"host": "127.0.0.1:8765", "content-type": "application/json", **extra}
            if client:
                response = client.request(method, path, headers=headers, content=raw, follow_redirects=False)
                code, fields, content = response.status_code, dict(response.headers.raw), response.content
            else:
                code, fields, content = asyncio.run(asgi_request(app, method, path, headers, raw))
            self.assertEqual(code, expected, (path, content[:300]))
            if path.startswith("/api/"):
                return json.loads(content)
            return fields, content

        self.assertEqual(request("/", 302)[0][b"location"], b"/dashboard")
        headers, html = request("/dashboard")
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertIn(b"EventSource", html)
        with patch.object(config, "ROOT", self.root):
            report = self.root / "reports/compendium-visualization.html"
            report.parent.mkdir()
            request("/compendium", 404)
            report.write_text("graph")
            self.assertEqual(request("/compendium")[1], b"graph")
            report.unlink()
            report.symlink_to(self.brief)
            request("/compendium", 404)
        self.assertEqual(request("/api/overview")["board"][0]["task_id"], "demo")
        self.assertEqual(request("/api/tasks/demo")["task_id"], "demo")
        request("/api/tasks/bad/id", 400)
        preview = request("/api/resume", body={"task_id": "demo", "member": "codex_rw", "dry_run": True})
        self.assertIn("demo-session-1", preview["command"])
        self.assertTrue(preview["dry_run"])
        request("/api/resume", 400, {"task_id": "../x"})
        request("/api/resume", 400, {"task_id": "demo", "dry_run": "false"})
        with patch.object(terminal, "open_new_terminal", return_value={}) as launch:
            self.assertFalse(request("/api/resume", body={"task_id": "demo"})["dry_run"])
            launch.assert_called_once()
        before = budget.ledger_path().read_bytes()
        for body in ({}, {"dry_run": True, "stale_hours": 1}):
            self.assertTrue(request("/api/cleanup", body=body)["dry_run"])
        self.assertEqual(before, budget.ledger_path().read_bytes())
        for body in ([], {"dry_run": 0}, {"stale_hours": -1}, {"stale_hours": True}):
            request("/api/cleanup", 400, body)
        with patch.object(cli, "cleanup_state") as clean, patch.object(cli, "resume_task") as resume:
            for path in ("/api/resume", "/api/cleanup"):
                request(path, 403, {}, origin="https://evil.example")
                request(path, 403, {}, **{"sec-fetch-site": "cross-site"})
                request(path, 403, {}, host="evil.example")
            clean.assert_not_called()
            resume.assert_not_called()

    def test_stream_changes_ping_and_disconnect(self):
        async def probe():
            request = AsyncMock()
            request.is_disconnected.side_effect = [False, False, False, True]
            with patch.object(dashboard, "time") as clock, patch.object(asyncio, "sleep", new_callable=AsyncMock) as wait:
                clock.monotonic.return_value = 0
                stream = dashboard._events(request)
                first = await anext(stream)
                self.assertTrue(first.startswith("event: overview\ndata: ") and first.endswith("\n\n"))
                self.assertEqual(json.loads(first.split("data: ", 1)[1])["live_tail"], [])
                (self.logs / "live.log").write_text("changed\n")
                self.assertIn("changed", await anext(stream))
                clock.monotonic.return_value = 15
                self.assertEqual(await anext(stream), ": ping\n\n")
                with self.assertRaises(StopAsyncIteration):
                    await anext(stream)
                self.assertEqual(wait.await_count, 3)
                wait.assert_awaited_with(1.0)
        asyncio.run(probe())

    def test_signature_tracks_day_rollover_and_cooldown_expiry(self):
        with patch.object(dashboard.budget, "today", return_value="2026-12-23"), patch.object(
            dashboard.quota,
            "list_cooldowns",
            return_value={"active": {"codex": {"reset_at": "2026-12-23T10:00:00+08:00"}}},
        ):
            active_sig = dashboard._signature()
        with patch.object(dashboard.budget, "today", return_value="2026-12-23"), patch.object(
            dashboard.quota, "list_cooldowns", return_value={"active": {}}
        ):
            expired_sig = dashboard._signature()
        with patch.object(dashboard.budget, "today", return_value="2026-12-24"), patch.object(
            dashboard.quota, "list_cooldowns", return_value={"active": {}}
        ):
            next_day_sig = dashboard._signature()
        with patch.object(dashboard.budget, "today", return_value="2026-12-23"), patch.object(
            dashboard.quota, "list_cooldowns", return_value={"active": {"codex": {"reset_at": "2026-12-23T11:00:00+08:00"}}}
        ):
            rescheduled_sig = dashboard._signature()
        self.assertNotEqual(active_sig, expired_sig)
        self.assertNotEqual(expired_sig, next_day_sig)
        self.assertNotEqual(active_sig, rescheduled_sig)
        with patch.object(dashboard.budget, "today", return_value="2026-12-23"), patch.object(
            dashboard.quota, "list_cooldowns", side_effect=ValueError("bad quota file")
        ):
            self.assertEqual(len(dashboard._signature()), 12)

    def test_signature_changes_across_local_hour_boundary(self):
        class FakeDateTime(datetime):
            current = datetime(2026, 12, 23, 10, 20, 15).astimezone()

            @classmethod
            def now(cls, tz=None):
                value = cls.current
                return value if tz is None else value.astimezone(tz)

        base = FakeDateTime.current
        with patch.object(dashboard, "datetime", FakeDateTime), patch.object(
            dashboard.budget, "today", return_value="2026-12-23"
        ), patch.object(dashboard.quota, "list_cooldowns", return_value={"active": {}}):
            with self.subTest(hour=10):
                FakeDateTime.current = base
                sig_10 = dashboard._signature()
                self.assertIn("2026-12-23T10", sig_10)
                self.assertEqual(dashboard._signature(), sig_10)
            with self.subTest(hour=11):
                FakeDateTime.current = base.replace(hour=11)
                sig_11 = dashboard._signature()
                self.assertIn("2026-12-23T11", sig_11)
        self.assertNotEqual(sig_10, sig_11)

    def test_token_timeline_buckets_totals_window_and_malformed(self):
        now = datetime(2026, 12, 23, 10, 37, 12).astimezone()
        current_hour = now.replace(minute=0, second=0, microsecond=0)
        inside = (current_hour - timedelta(hours=2, minutes=15)).isoformat()
        oldest_inside = (current_hour - timedelta(hours=22, minutes=30)).isoformat()
        too_old = (current_hour - timedelta(hours=23, minutes=1)).isoformat()
        too_future = (current_hour + timedelta(hours=1, minutes=1)).isoformat()
        finished_inside = current_hour.replace(minute=5).isoformat()
        started_outside = (current_hour - timedelta(hours=30)).isoformat()
        snapshot = {
            "attempts": [
                {
                    "attempt_id": "a1", "member": "deepseek_rw",
                    "finished_at": finished_inside, "started_at": started_outside,
                    "input_tokens": 100, "output_tokens": 20,
                    "cached_input_tokens": 60, "uncached_input_tokens": 40,
                },
                {
                    "attempt_id": "a2", "member": "codex_ro",
                    "started_at": inside, "recorded_at": finished_inside,
                    "input_tokens": 50, "output_tokens": 5,
                    "cached_input_tokens": 10, "uncached_input_tokens": 40,
                },
                {
                    "attempt_id": "a3", "member": "codex",
                    "recorded_at": oldest_inside,
                    "input_tokens": 30, "output_tokens": 0,
                    "cached_input_tokens": 0, "uncached_input_tokens": 30,
                },
                {
                    "attempt_id": "old", "member": "deepseek",
                    "finished_at": too_old, "started_at": too_old,
                    "input_tokens": 9999, "output_tokens": 9999,
                },
                {
                    "attempt_id": "future", "member": "deepseek",
                    "finished_at": too_future,
                    "input_tokens": 8888, "output_tokens": 8888,
                },
                {
                    "attempt_id": "malformed", "member": "deepseek",
                    "finished_at": "not-a-date",
                    "started_at": "2026-13-99T99:99:99Z",
                    "recorded_at": None,
                    "input_tokens": 7777, "output_tokens": 7777,
                },
                {
                    "attempt_id": "not-a-mapping", "member": "deepseek",
                },
            ],
        }
        snapshot["attempts"].append("garbage")
        timeline = dashboard._build_token_timeline(snapshot, now=now)
        self.assertEqual(timeline["bucket_minutes"], 60)
        self.assertEqual(timeline["window_hours"], 24)
        self.assertEqual(len(timeline["buckets"]), 24)
        self.assertEqual(timeline["buckets"][0]["hour"],
                         (current_hour - timedelta(hours=23)).strftime("%Y-%m-%dT%H:%M"))
        self.assertEqual(timeline["buckets"][0]["label"],
                         (current_hour - timedelta(hours=23)).strftime("%H:%M"))
        self.assertEqual(timeline["buckets"][-1]["hour"],
                         current_hour.strftime("%Y-%m-%dT%H:%M"))
        for bucket in timeline["buckets"]:
            self.assertEqual(set(bucket), {
                "hour", "label", "tokens", "cached", "uncached", "output", "calls",
            })
        self.assertEqual(timeline["total_tokens"], 100 + 20 + 50 + 5 + 30)
        self.assertEqual(timeline["total_calls"], 3)
        self.assertEqual(sum(bucket["tokens"] for bucket in timeline["buckets"]),
                         timeline["total_tokens"])
        self.assertEqual(sum(bucket["calls"] for bucket in timeline["buckets"]),
                         timeline["total_calls"])
        # finished_at wins over started_at; _ro / _rw canonicalize to canonical member ids.
        by_member = timeline["by_member"]
        self.assertEqual(set(by_member), {"deepseek", "codex"})
        self.assertEqual(by_member["deepseek"]["total_tokens"], 120)
        self.assertEqual(by_member["deepseek"]["total_calls"], 1)
        self.assertEqual(by_member["codex"]["total_tokens"], 85)
        self.assertEqual(by_member["codex"]["total_calls"], 2)
        self.assertEqual(
            sum(item["total_tokens"] for item in by_member.values()),
            timeline["total_tokens"],
        )
        self.assertEqual(
            sum(item["total_calls"] for item in by_member.values()),
            timeline["total_calls"],
        )
        for item in by_member.values():
            self.assertEqual(len(item["buckets"]), 24)
            self.assertEqual(sum(bucket["tokens"] for bucket in item["buckets"]),
                             item["total_tokens"])
            self.assertEqual(sum(bucket["calls"] for bucket in item["buckets"]),
                             item["total_calls"])
        deepseek_hour = timeline["buckets"][-1]
        self.assertEqual(deepseek_hour["tokens"], 120)
        self.assertEqual(deepseek_hour["cached"], 60)
        self.assertEqual(deepseek_hour["uncached"], 40)
        self.assertEqual(deepseek_hour["output"], 20)
        self.assertEqual(deepseek_hour["calls"], 1)
        self.assertEqual(timeline["buckets"][0]["tokens"], 30)
        json.dumps(timeline)

    def test_token_timeline_in_overview_and_legacy_fields(self):
        day = budget.today()
        expected_summary = budget.summarize(day)
        expected_report = dashboard.router.cost_efficiency_report(day)
        with patch.object(
            budget, "ledger_snapshot", wraps=budget.ledger_snapshot
        ) as ledger, patch.object(pm, "board", wraps=pm.board) as board:
            data = dashboard.build_overview_payload(day=day, live_lines=0)
        # The whole overview reads the ledger exactly once and reuses the snapshot.
        self.assertEqual(ledger.call_count, 1)
        ledger.assert_called_once_with()
        self.assertEqual(board.call_count, 1)
        self.assertEqual(data["budget"], expected_summary)
        self.assertEqual(data["report"], expected_report)
        self.assertIn("token_timeline", data)
        timeline = data["token_timeline"]
        self.assertEqual(len(timeline["buckets"]), 24)
        self.assertEqual(timeline["total_tokens"], 25)
        self.assertEqual(timeline["total_calls"], 1)
        self.assertEqual(timeline["by_member"]["codex"]["total_tokens"], 25)
        for legacy in ("ok", "generated_at", "active_pm", "members", "runs",
                       "board", "report", "budget", "live_tail"):
            self.assertIn(legacy, data)
        json.dumps(data)

    def test_ui_command(self):
        env = dict(os.environ, COWORK_MCP_HOST="localhost", COWORK_MCP_PORT="19876")
        proc = subprocess.run([sys.executable, "-B", "manage.py", "ui", "--json"], cwd=ROOT, env=env,
                              check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(proc.stdout), {
            "ok": True, "url": "http://localhost:19876/dashboard", "running": False,
            "pid": None, "stale": False, "opened": False,
        })
        health = dict(ok=True, running=True, pid=123, stale=False)
        with patch.object(cli, "_http_mcp_health", return_value=health), patch.object(sys, "platform", "darwin"), \
                patch.object(subprocess, "run") as launch, contextlib.redirect_stdout(io.StringIO()) as output:
            launch.return_value.returncode = 0
            self.assertEqual(cli.main(["ui", "--open", "--json"]), 0)
            result = json.loads(output.getvalue())
            self.assertTrue(result["opened"])
            launch.assert_called_once_with(["open", result["url"]], check=False)

    def test_html_offline(self):
        html = Path(dashboard.__file__).with_suffix(".html").read_text(encoding="utf-8")
        self.assertNotRegex(html, r"(?i)https?://|@import|<script[^>]+src=|<link[^>]+stylesheet")
        self.assertNotIn("innerHTML", html)
        for marker in (
            "history?",
            'id="historyBar"',
            'id="rangeButtons"',
            'id="historyDay"',
            'id="historyBackToday"',
            'id="scopeBadge"',
            'id="trend"',
            'id="trendGranularity"',
            'id="trendMetric"',
            'id="trendChart"',
            'id="teamScopeLabel"',
            'id="costTitle"',
            "historyReqSeq",
        ):
            self.assertIn(marker, html)

    def test_antigravity_local_transcript_usage_in_overview(self):
        brain_root = self.root / "agy_brain"
        log_dir = brain_root / "conv-demo" / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        now_dt = datetime.now().astimezone()
        ts1 = now_dt.isoformat(timespec="seconds")
        ts2 = (now_dt - timedelta(hours=1)).isoformat(timespec="seconds")
        (log_dir / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "USER_INPUT", "created_at": ts1, "content": "SECRET_DO_NOT_LEAK"}),
                json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "created_at": ts1,
                    "input_tokens": 1000,
                    "cache_read_tokens": 9000,
                    "output_tokens": 500,
                    "content": "SECRET_ASSISTANT_TEXT",
                }),
                json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "created_at": ts2,
                    "input_tokens": 500,
                    "cache_read_tokens": 4500,
                    "output_tokens": 250,
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"COWORK_ANTIGRAVITY_BRAIN_DIR": str(brain_root)}):
            payload = dashboard.build_overview_payload()
        raw_dump = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SECRET_DO_NOT_LEAK", raw_dump)
        self.assertNotIn("SECRET_ASSISTANT_TEXT", raw_dump)
        agy = next(m for m in payload["members"] if m["id"] == "antigravity")
        expected_today_calls = 2 if now_dt.date() == (now_dt - timedelta(hours=1)).date() else 1
        self.assertEqual(agy["today"]["calls"], expected_today_calls)
        self.assertAlmostEqual(agy["today"]["cache_hit_ratio"], 0.9, places=3)
        tl_agy = payload["token_timeline"]["by_member"]["antigravity"]
        self.assertEqual(tl_agy["total_calls"], 2)
        self.assertEqual(tl_agy["total_tokens"], (1000 + 9000 + 500) + (500 + 4500 + 250))

    def _seed_history_ledger(self):
        today_str = budget.today()
        today_dt = datetime.strptime(today_str, "%Y-%m-%d").date()
        d_m1 = (today_dt - timedelta(days=1)).isoformat()
        d_m3 = (today_dt - timedelta(days=3)).isoformat()
        events = [
            # today-3d: measured dispatch with cache + passed acceptance (first pass)
            {
                "ts": f"{d_m3}T09:00:00+08:00", "day": d_m3, "attempt_id": "h-a3",
                "phase": "start", "member": "codex", "worker": "codex_rw",
                "model": "gpt-5", "task_kind": "code", "task_id": "t-m3",
                "input_tokens": 100, "output_tokens": 0, "estimated": True, "outcome": "running",
            },
            {
                "ts": f"{d_m3}T09:01:00+08:00", "day": d_m3, "attempt_id": "h-a3",
                "phase": "finish", "outcome": "ok", "input_tokens": 100,
                "cached_input_tokens": 40, "uncached_input_tokens": 60,
                "output_tokens": 20, "estimated": False, "cached": False,
            },
            {
                "ts": f"{d_m3}T09:05:00+08:00", "day": d_m3, "attempt_id": "h-acc3",
                "phase": "acceptance", "kind": "acceptance", "member": "codex",
                "task_kind": "code", "outcome": "passed", "task_id": "t-m3",
                "source_attempt_id": "h-a3",
            },
            # today-1d: estimated dispatch without day field (fallback to ts) + cache hit + passed
            {
                "ts": f"{d_m1}T11:00:00+08:00", "attempt_id": "h-a1",
                "phase": "start", "member": "deepseek", "worker": "deepseek_rw",
                "model": "deepseek-reasoner", "task_kind": "code", "task_id": "t-m1",
                "input_tokens": 80, "output_tokens": 0, "estimated": True, "outcome": "running",
            },
            {
                "ts": f"{d_m1}T11:02:00+08:00", "attempt_id": "h-a1",
                "phase": "finish", "outcome": "ok", "input_tokens": 80,
                "cached_input_tokens": 0, "uncached_input_tokens": 80,
                "output_tokens": 15, "estimated": True, "cached": False,
            },
            {
                "ts": f"{d_m1}T11:03:00+08:00", "day": d_m1, "attempt_id": "h-cache1",
                "phase": "finish", "kind": "dispatch", "member": "deepseek",
                "task_kind": "code", "task_id": "t-m1", "input_tokens": 0,
                "output_tokens": 0, "cached": True, "outcome": "cache_hit",
            },
            {
                "ts": f"{d_m1}T11:10:00+08:00", "attempt_id": "h-acc1",
                "phase": "acceptance", "kind": "acceptance", "member": "deepseek",
                "task_kind": "code", "outcome": "passed", "task_id": "t-m1",
                "source_attempt_id": "h-a1",
            },
        ]
        with budget.ledger_path().open("a", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return today_str, d_m1, d_m3

    def test_history_payload_ranges_and_drilldown(self):
        today_str, d_m1, d_m3 = self._seed_history_ledger()

        with patch.object(budget, "ledger_snapshot", wraps=budget.ledger_snapshot) as ledger:
            today_data = dashboard.build_history_payload(today=today_str)
        self.assertEqual(ledger.call_count, 1)
        ledger.assert_called_once_with()
        self.assertTrue(today_data["ok"] and today_data["generated_at"])
        self.assertEqual(today_data["scope"], {
            "mode": "today",
            "day": today_str,
            "label": f"今日 ({today_str})",
            "start_day": today_str,
            "end_day": today_str,
            "day_count": 1,
            "is_today": True,
            "today": today_str,
        })
        self.assertEqual(today_data["available_days"], [today_str, d_m1, d_m3])
        self.assertEqual(today_data["available_day_stats"], [
            {"day": today_str, "calls": 1, "total_tokens": 25},
            {"day": d_m1, "calls": 1, "total_tokens": 95},
            {"day": d_m3, "calls": 1, "total_tokens": 120},
        ])
        self.assertEqual(today_data["summary"]["totals"]["calls"], 1)
        self.assertEqual(today_data["summary"]["acceptance"]["failed"], 1)
        self.assertEqual(today_data["summary"]["acceptance"]["passed"], 0)
        self.assertEqual(today_data["report"]["total_tasks"], 1)
        self.assertEqual(today_data["report"]["avg_rework_rounds"], 1.0)
        selected_today = [item["day"] for item in today_data["daily"] if item["selected"]]
        self.assertEqual(selected_today, [today_str])

        # day auto-inference and explicit range=day
        day_data = dashboard.build_history_payload(day=d_m1, today=today_str)
        self.assertEqual(day_data["scope"]["mode"], "day")
        self.assertEqual(day_data["scope"]["label"], f"单日 {d_m1}")
        self.assertFalse(day_data["scope"]["is_today"])
        self.assertEqual(day_data["summary"]["totals"]["calls"], 1)
        self.assertEqual(day_data["summary"]["totals"]["estimated_calls"], 1)
        self.assertEqual(day_data["summary"]["totals"]["cache_hits"], 1)
        self.assertEqual(day_data["summary"]["acceptance"]["passed"], 1)
        self.assertEqual(day_data["summary"]["acceptance"]["pass_rate"], 1.0)
        self.assertEqual(day_data["report"]["first_pass_tasks"], 1)
        self.assertEqual([item["day"] for item in day_data["daily"] if item["selected"]], [d_m1])

        # 7d range
        seven_data = dashboard.build_history_payload(range_mode="7d", today=today_str)
        self.assertEqual(seven_data["scope"]["mode"], "7d")
        self.assertEqual(seven_data["scope"]["label"], "近 7 天")
        self.assertEqual(seven_data["scope"]["day_count"], 7)
        self.assertEqual(len(seven_data["daily"]), 7)
        self.assertTrue(all(item["selected"] for item in seven_data["daily"]))
        self.assertEqual(seven_data["summary"]["totals"]["calls"], 3)
        self.assertEqual(seven_data["summary"]["totals"]["cache_hits"], 1)
        self.assertEqual(seven_data["summary"]["totals"]["input_tokens"], 200)
        self.assertEqual(seven_data["summary"]["totals"]["cached_input_tokens"], 48)
        self.assertEqual(seven_data["summary"]["totals"]["uncached_input_tokens"], 152)
        self.assertEqual(seven_data["summary"]["totals"]["output_tokens"], 40)
        self.assertEqual(seven_data["summary"]["acceptance"]["passed"], 2)
        self.assertEqual(seven_data["summary"]["acceptance"]["failed"], 1)
        self.assertEqual(seven_data["report"]["total_tasks"], 3)
        self.assertEqual(seven_data["report"]["passed_tasks"], 2)
        self.assertEqual(seven_data["report"]["first_pass_tasks"], 2)
        self.assertEqual(seven_data["report"]["first_pass_rate"], 1.0)
        self.assertEqual(seven_data["report"]["estimated_calls"], 1)

        # 30d range
        thirty_data = dashboard.build_history_payload(range_mode="30d", today=today_str)
        self.assertEqual(thirty_data["scope"]["label"], "近 30 天")
        self.assertEqual(len(thirty_data["daily"]), 30)
        self.assertTrue(all(item["selected"] for item in thirty_data["daily"]))
        self.assertEqual(thirty_data["summary"]["totals"]["calls"], 3)

        # all range
        all_data = dashboard.build_history_payload(range_mode="all", today=today_str)
        self.assertEqual(all_data["scope"]["label"], "全部累计")
        self.assertEqual(all_data["scope"]["start_day"], d_m3)
        self.assertEqual(all_data["scope"]["end_day"], today_str)
        self.assertEqual(len(all_data["daily"]), 4)
        self.assertTrue(all(item["selected"] for item in all_data["daily"]))
        by_day = {item["day"]: item for item in all_data["daily"]}
        self.assertEqual(by_day[d_m3]["cache_hit_ratio"], 0.4)
        self.assertEqual(by_day[d_m3]["total_tokens"], 120)
        self.assertEqual(by_day[d_m1]["estimated_calls"], 1)
        self.assertEqual(by_day[today_str]["acceptance_failed"], 1)
        json.dumps(all_data)

    def test_history_http_route_and_validation(self):
        today_str, d_m1, _d_m3 = self._seed_history_ledger()
        from cowork.mcp_server import mcp
        app = mcp.streamable_http_app()
        client = None
        if importlib.util.find_spec("httpx"):
            from starlette.testclient import TestClient
            client = TestClient(app, base_url="http://127.0.0.1:8765")
            self.addCleanup(client.close)

        def request(path, expected=200):
            headers = {"host": "127.0.0.1:8765"}
            if client:
                response = client.request("GET", path, headers=headers, follow_redirects=False)
                code, fields, content = response.status_code, dict(response.headers.raw), response.content
            else:
                code, fields, content = asyncio.run(asgi_request(app, "GET", path, headers, b""))
            self.assertEqual(code, expected, (path, content[:300]))
            self.assertEqual(fields.get(b"cache-control"), b"no-store")
            return json.loads(content)

        default_payload = request("/api/history")
        self.assertEqual(default_payload["scope"]["mode"], "today")
        self.assertEqual(default_payload["scope"]["day"], today_str)

        seven_payload = request("/api/history?range=7d")
        self.assertEqual(seven_payload["scope"]["mode"], "7d")
        self.assertEqual(seven_payload["summary"]["totals"]["calls"], 3)

        all_payload = request("/api/history?range=all")
        self.assertEqual(all_payload["scope"]["mode"], "all")
        self.assertEqual(all_payload["summary"]["totals"]["calls"], 3)

        inferred_day = request(f"/api/history?day={d_m1}")
        self.assertEqual(inferred_day["scope"]["mode"], "day")
        self.assertEqual(inferred_day["scope"]["day"], d_m1)
        self.assertEqual(inferred_day["summary"]["totals"]["calls"], 1)

        explicit_day = request(f"/api/history?range=day&day={d_m1}")
        self.assertEqual(explicit_day["scope"]["mode"], "day")
        self.assertEqual(explicit_day["scope"]["day"], d_m1)

        for bad_path in (
            "/api/history?range=bad",
            "/api/history?range=day",
            "/api/history?range=day&day=2026-02-30",
            "/api/history?range=7d&day=2026-12-23",
        ):
            with self.subTest(path=bad_path):
                err = request(bad_path, expected=400)
                self.assertFalse(err["ok"])
                self.assertTrue(err["reason"])

    def test_agy_transcript_incremental_byte_offset_partial_line_and_reset(self):
        transcript = self.root / "agy_inc" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        now_dt = datetime.now().astimezone()
        ts1 = (now_dt - timedelta(minutes=10)).isoformat(timespec="seconds")
        ts2 = (now_dt - timedelta(minutes=5)).isoformat(timespec="seconds")
        ts3 = now_dt.isoformat(timespec="seconds")

        line1 = (json.dumps({
            "type": "PLANNER_RESPONSE",
            "created_at": ts1,
            "input_tokens": 100,
            "cache_read_tokens": 400,
            "output_tokens": 20,
        }) + "\n").encode("utf-8")
        line2 = (json.dumps({
            "type": "PLANNER_RESPONSE",
            "created_at": ts2,
            "input_tokens": 200,
            "cache_read_tokens": 800,
            "output_tokens": 40,
        }) + "\n").encode("utf-8")

        dashboard._AGY_TRANSCRIPT_CACHE.clear()
        transcript.write_bytes(line1)

        # 1. Initial full parse from offset 0
        rows_1 = dashboard._parse_antigravity_transcript_usage(transcript)
        self.assertEqual(len(rows_1), 1)
        self.assertEqual(rows_1[0][2:], (100, 400, 20))
        cached_1 = dashboard._AGY_TRANSCRIPT_CACHE[str(transcript)]
        self.assertEqual(len(cached_1), 5)
        self.assertEqual(cached_1[3], len(line1))
        # Mutating caller's returned list MUST NOT corrupt cache
        rows_1.clear()

        # 2. Unchanged (st_ino, st_mtime_ns, st_size) hits cache without opening file
        with patch.object(Path, "open", side_effect=AssertionError("should hit cache")):
            rows_hit = dashboard._parse_antigravity_transcript_usage(transcript)
        self.assertEqual(len(rows_hit), 1)

        # 3. Append half of line2 (no trailing newline): byte_offset must NOT advance
        half = len(line2) // 2
        with transcript.open("ab") as fh:
            fh.write(line2[:half])
        rows_partial = dashboard._parse_antigravity_transcript_usage(transcript)
        self.assertEqual(len(rows_partial), 1)
        self.assertEqual(dashboard._AGY_TRANSCRIPT_CACHE[str(transcript)][3], len(line1))

        # 4. Append remaining half of line2 ending in '\n': incremental seek(len(line1)) parses line2
        seeks: list[int] = []
        real_open = Path.open

        def spy_open(path_obj, *args, **kwargs):
            handle = real_open(path_obj, *args, **kwargs)
            if path_obj == transcript:
                orig_seek = handle.seek
                def tracked_seek(offset, whence=0):
                    seeks.append(offset)
                    return orig_seek(offset, whence)
                handle.seek = tracked_seek  # type: ignore[attr-defined]
            return handle

        with transcript.open("ab") as fh:
            fh.write(line2[half:])
        with patch.object(Path, "open", autospec=True, side_effect=spy_open):
            rows_2 = dashboard._parse_antigravity_transcript_usage(transcript)
        self.assertEqual(seeks, [len(line1)])
        self.assertEqual(len(rows_2), 2)
        self.assertEqual(rows_2[1][2:], (200, 800, 40))
        self.assertEqual(dashboard._AGY_TRANSCRIPT_CACHE[str(transcript)][3], len(line1) + len(line2))

        # 5. Truncation (st_size < byte_offset) resets and re-parses from offset 0
        line3 = (json.dumps({
            "type": "PLANNER_RESPONSE",
            "created_at": ts3,
            "input_tokens": 50,
            "cache_read_tokens": 50,
            "output_tokens": 10,
        }) + "\n").encode("utf-8")
        self.assertLess(len(line3), len(line1) + len(line2))
        transcript.write_bytes(line3)
        rows_trunc = dashboard._parse_antigravity_transcript_usage(transcript)
        self.assertEqual(len(rows_trunc), 1)
        self.assertEqual(rows_trunc[0][2:], (50, 50, 10))
        self.assertEqual(dashboard._AGY_TRANSCRIPT_CACHE[str(transcript)][3], len(line3))

        # 6. Atomic file replacement (new st_ino, even if larger) re-parses from offset 0
        replacement = transcript.with_suffix(".tmp")
        replacement.write_bytes(line1 + line3)
        os.replace(replacement, transcript)
        rows_replaced = dashboard._parse_antigravity_transcript_usage(transcript)
        self.assertEqual(len(rows_replaced), 2)
        self.assertEqual([r[2] for r in rows_replaced], [100, 50])

    def test_overview_exposes_agy_active_mode_and_signature_tracks_mode_expiry(self):
        data_default = dashboard.build_overview_payload(day=budget.today())
        by_id_default = {m["id"]: m for m in data_default["members"]}
        self.assertIsNone(by_id_default["agy_worker"]["active_mode"])
        sig_default = dashboard._signature()

        reset_at = (datetime.now().astimezone() + timedelta(hours=3)).isoformat(timespec="seconds")
        quota.set_member_mode("agy_worker", "high_quality", reset_at=reset_at, reason="冲刺模式")
        sig_hq = dashboard._signature()
        self.assertNotEqual(sig_default, sig_hq)
        self.assertEqual(len(sig_hq), 12)

        data_hq = dashboard.build_overview_payload(day=budget.today())
        by_id_hq = {m["id"]: m for m in data_hq["members"]}
        self.assertEqual(by_id_hq["agy_worker"]["active_mode"], {
            "mode": "high_quality",
            "reset_at": reset_at,
            "fallback_mode": "cost_effective",
        })
        self.assertIsNone(by_id_hq["codex"]["active_mode"])

        quota.clear_member_mode("agy_worker")
        data_cleared = dashboard.build_overview_payload(day=budget.today())
        by_id_cleared = {m["id"]: m for m in data_cleared["members"]}
        self.assertIsNone(by_id_cleared["agy_worker"]["active_mode"])
