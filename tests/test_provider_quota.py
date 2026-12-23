"""Unit tests for official read-only provider quota parsers and dashboard integration."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import dashboard, provider_quota


class ProviderQuotaParserTests(unittest.TestCase):
    def test_parse_agy_usage_picks_tightest_gemini_bucket(self) -> None:
        sample = {
            "status": "SUCCESS",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.7909,
                                    "reset_time": "2026-12-29T02:32:17Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.9803,
                                    "reset_time": "2026-12-23T11:50:34Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.1},
                            ],
                        },
                    ],
                },
            },
        }
        parsed = provider_quota.parse_agy_usage(sample, fetched_ts=1700000000.0)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["member"], "antigravity")
        self.assertEqual(parsed["source"], "official_cli")
        self.assertAlmostEqual(parsed["remaining_ratio"], 0.7909, places=4)
        self.assertEqual(parsed["window_label"], "周限额")
        self.assertEqual(parsed["reset_at"], "2026-12-29T02:32:17Z")

    def test_parse_codex_rate_limits_picks_tightest_window(self) -> None:
        sample = {
            "id": 2,
            "result": {
                "rateLimits": {
                    "limitId": "codex",
                    "planType": "plus",
                    "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": 1798027551},
                    "secondary": {"usedPercent": 98, "windowDurationMins": 10080, "resetsAt": 1798354011},
                }
            },
        }
        parsed = provider_quota.parse_codex_rate_limits(sample, fetched_ts=1700000000.0)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["member"], "codex")
        self.assertEqual(parsed["source"], "official_cli")
        self.assertEqual(parsed["plan"], "plus")
        self.assertAlmostEqual(parsed["remaining_ratio"], 0.02, places=4)
        self.assertEqual(parsed["window_label"], "周限额")
        self.assertIsNotNone(parsed["reset_at"])

    def test_parse_grok_usage_computes_remaining(self) -> None:
        sample = {
            "status": "ok",
            "plan": "Free",
            "usedPercent": 50.0,
            "resetsAt": "2027-01-22T16:08:13Z",
        }
        parsed = provider_quota.parse_grok_usage(sample, fetched_ts=1700000000.0)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["member"], "grok")
        self.assertAlmostEqual(parsed["remaining_ratio"], 0.5, places=4)
        self.assertEqual(parsed["window_label"], "Free限额")
        self.assertEqual(parsed["reset_at"], "2027-01-22T16:08:13Z")

    def test_parse_deepseek_balance_computes_ratio_against_300_cap(self) -> None:
        sample = {
            "is_available": True,
            "balance_infos": [
                {"currency": "CNY", "total_balance": "109.48", "granted_balance": "0.00", "topped_up_balance": "109.48"}
            ],
        }
        parsed = provider_quota.parse_deepseek_balance(sample, cap_cny=300.0, fetched_ts=1700000000.0)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["member"], "deepseek")
        self.assertEqual(parsed["source"], "official_api")
        self.assertAlmostEqual(parsed["remaining_ratio"], round(109.48 / 300.0, 4), places=4)
        self.assertAlmostEqual(parsed["balance_amount"], 109.48, places=2)
        self.assertEqual(parsed["balance_currency"], "CNY")
        self.assertAlmostEqual(parsed["balance_cap"], 300.0, places=2)

        zero_parsed = provider_quota.parse_deepseek_balance(
            {"is_available": False, "balance_infos": [{"currency": "CNY", "total_balance": "0.00"}]},
            cap_cny=300.0,
            fetched_ts=1700000000.0,
        )
        self.assertIsNotNone(zero_parsed)
        assert zero_parsed is not None
        self.assertEqual(zero_parsed["remaining_ratio"], 0.0)

    def test_cache_respects_max_age(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache.json"
            now = time.time()
            provider_quota._write_disk_cache(
                {
                    "codex": {"remaining_ratio": 0.02, "fetched_ts": now - 60, "window_label": "周限额"},
                    "grok": {"remaining_ratio": 0.5, "fetched_ts": now - 5000, "window_label": "Free限额"},
                },
                path=cache_file,
            )
            fresh = provider_quota.get_cached_quotas(max_age_sec=1800, now_ts=now, path=cache_file)
            self.assertIn("codex", fresh)
            self.assertNotIn("grok", fresh)


class DashboardOfficialQuotaIntegrationTests(unittest.TestCase):
    def test_official_quota_drives_green_yellow_red_and_exhausted(self) -> None:
        entry = {"paused": False}
        empty_today = {"calls": 0, "input_tokens": 0, "output_tokens": 0}

        q_green = dashboard._member_quota(
            "antigravity", entry, None, {}, empty_today,
            official_quota={"remaining_ratio": 0.79, "source": "official_cli", "window_label": "周限额", "reset_at": "2026-12-29T02:32:17Z"},
        )
        self.assertEqual(q_green["state"], "available")
        self.assertAlmostEqual(q_green["remaining_ratio"], 0.79)
        self.assertEqual(q_green["source"], "official_cli")

        q_yellow = dashboard._member_quota(
            "codex", entry, None, {}, empty_today,
            official_quota={"remaining_ratio": 0.35, "source": "official_cli", "window_label": "周限额"},
        )
        self.assertEqual(q_yellow["state"], "warn")
        self.assertAlmostEqual(q_yellow["remaining_ratio"], 0.35)

        q_red = dashboard._member_quota(
            "codex", entry, None, {}, empty_today,
            official_quota={"remaining_ratio": 0.02, "source": "official_cli", "window_label": "周限额"},
        )
        self.assertEqual(q_red["state"], "low")
        self.assertAlmostEqual(q_red["remaining_ratio"], 0.02)

        q_zero = dashboard._member_quota(
            "codex", entry, None, {}, empty_today,
            official_quota={"remaining_ratio": 0.0, "source": "official_cli", "window_label": "周限额"},
        )
        self.assertEqual(q_zero["state"], "exhausted")
        self.assertEqual(q_zero["remaining_ratio"], 0.0)

    def test_cooldown_and_paused_override_official_quota(self) -> None:
        empty_today = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        official = {"remaining_ratio": 0.5, "source": "official_cli", "window_label": "Free限额"}

        q_cd = dashboard._member_quota(
            "grok", {"paused": False},
            {"reset_at": "2026-12-23T17:05:00+08:00", "recorded_at": "2026-12-23T14:06:00+08:00", "reason": "limit"},
            {}, empty_today, official_quota=official,
        )
        self.assertEqual(q_cd["state"], "cooldown")
        self.assertEqual(q_cd["remaining_ratio"], 0.0)

        q_paused = dashboard._member_quota(
            "claude", {"paused": True}, None, {}, empty_today, official_quota=official,
        )
        self.assertEqual(q_paused["state"], "paused")
        self.assertEqual(q_paused["remaining_ratio"], 0.0)

    def test_disable_env_returns_empty_and_skips_poller(self) -> None:
        with mock.patch.dict(os.environ, {"COWORK_DISABLE_PROVIDER_QUOTA": "1"}):
            self.assertEqual(provider_quota.get_cached_quotas(), {})
            self.assertFalse(provider_quota.ensure_poller_started())


if __name__ == "__main__":
    unittest.main()
