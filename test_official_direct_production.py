"""Production integration simulation: no network or real notifications."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import checker
from official_direct_source import OfficialDirectSource
from test_cgv_first_party_publisher import row
from test_delivery_support import acknowledge_embeds


class OfficialDirectProductionTests(unittest.TestCase):
    def test_qualified_first_party_is_first_and_deduplicated(self):
        day = "20991218"
        target = {"id": "watch", "enabled": True, "label": "테스트 영화",
                  "theater_code": "0128", "theater_name": "CGV 울산삼산",
                  "date_range": {"start": day, "end": day},
                  "movie_aliases": ["테스트 영화"], "screen_keywords": [],
                  "require_sale_open": True, "min_remaining_seats": 1,
                  "scan_strategy": {"priority_range": {"start": day, "end": day},
                                    "priority_interval_minutes": 5, "full_interval_minutes": 30}}
        settings = {"permission_reference": "offline-test", "qualification_id": "fixture-only"}
        policy = Mock(return_value={"status": "public_policy_candidate_only"})
        collect = Mock(return_value=[row(day, salYn="N")])
        def make_adapter(cfg, state, browser_factory):
            return OfficialDirectSource(cfg, state, lambda: object(), policy_check=policy, collector=collect)
        with tempfile.TemporaryDirectory() as tmp:
            config, state, runtime = (Path(tmp) / x for x in ("config.json", "state.json", "runtime.json"))
            config.write_text(json.dumps({"targets": [target]}), encoding="utf-8")
            state.write_text(json.dumps({"version": 2, "seen": {}, "fallback_seen": {}}), encoding="utf-8")
            with (
                patch.object(checker, "CONFIG_PATH", config), patch.object(checker, "STATE_PATH", state),
                patch.object(checker, "RUNTIME_STATUS_PATH", runtime),
                patch.object(checker, "planned_dates", return_value=[day]),
                patch.object(checker, "official_direct_settings", return_value=settings),
                patch.object(checker, "OfficialDirectSource", side_effect=make_adapter),
                patch.object(checker, "verified_feed_enabled", return_value=False),
                patch.object(checker, "read_cinema_snapshot", side_effect=AssertionError("independent provider requested")) as independent,
                patch.object(checker, "_fetch_priority_public_with_retry", side_effect=AssertionError("legacy provider requested")) as legacy,
                patch.object(checker, "merge_emergency_seen_from_worker", return_value=False),
                patch.object(checker, "send_health_message", return_value=True),
                patch.object(checker, "record_shadow", return_value=False),
                patch.object(checker, "CgvBrowser", side_effect=AssertionError("network browser requested")),
                patch.object(checker, "send_discord_embeds", side_effect=acknowledge_embeds) as send,
            ):
                checker.run_checker()
                send.assert_not_called()
                collect.return_value = [row(day)]
                checker.run_checker()
                send.assert_called_once()
                result = json.loads(runtime.read_text())
                self.assertEqual(result["targets"][0]["detection_mode"], "verified_feed")
                self.assertEqual(result["collection"]["outcome"], "collected")
                self.assertEqual(result["collection_pages"][0]["source_origin"], "cgv_first_party")
                self.assertIsNotNone(result["last_cgv_success_at"])
                self.assertEqual(result["official_direct"]["attempted_pages"], 1)
                self.assertEqual(len(json.loads(state.read_text())["seen"]["watch"]), 1)
                collect.return_value = [row(day, frSeatCnt="400")]
                checker.run_checker()
                send.assert_called_once()
                independent.assert_not_called()
                legacy.assert_not_called()

    def test_browser_restrictions_stop_before_alternate_capture(self):
        browser = object.__new__(checker.CgvBrowser)
        browser.driver = Mock()
        for status in (401, 403, 429):
            with patch.object(browser, "_consume_performance_schedule", return_value={"ok": False, "status": status}):
                self.assertEqual(browser._consume_browser_schedule("0128", "20991218")["status"], status)
        browser.driver.execute_script.assert_not_called()

    def test_only_exact_official_https_host_matches(self):
        browser = object.__new__(checker.CgvBrowser)
        path = "/cnm/atkt/searchMovScnInfo?siteNo=0128&scnYmd=20991218"
        self.assertTrue(browser._schedule_url_matches("https://api.cgv.co.kr" + path, "0128", "20991218"))
        for host in ("https://api.cgv.co.kr.example.test", "http://api.cgv.co.kr", "https://example.test"):
            self.assertFalse(browser._schedule_url_matches(host + path, "0128", "20991218"))


if __name__ == "__main__":
    unittest.main()
