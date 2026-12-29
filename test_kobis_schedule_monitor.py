import unittest
import requests
import copy
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import kobis_schedule_monitor as monitor

WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/test-only"
MID = "123456789012345679"


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.day = datetime.now(monitor.KST).date() + timedelta(days=3)
        ds = self.day.strftime("%Y%m%d")
        self.target = {"id": "test", "enabled": True, "theater_code": "0128",
                       "theater_name": "CGV 울산삼산", "label": "너의 이름은.",
                       "movie_aliases": ["너의 이름은. 4K 리마스터링"],
                       "date_range": {"start": ds, "end": ds}}
        self.cfg = {"targets": [self.target]}

    def test_target_scope(self):
        self.assertEqual(monitor.target_for(self.cfg, self.day)[1], self.day)
        self.assertIsNone(monitor.target_for(self.cfg, self.day + timedelta(days=1)))
        self.assertIsNone(monitor.target_for({"targets": []}, self.day))

    def test_parse_real_format_and_exact_target(self):
        body = (
            f"정보\n{monitor.date_label(self.day)}\n이전\n다음\n"
            "6층 1관(SCREENX)\n어벤져스: 둠스데이(ScreenX)\n09:40\n12:45\n"
            "8층 6관\n너의 이름은. 4K 리마스터링(디지털)\n13:10\n18:25\n"
            "8층 7관\n너의 이름은. 패러디(디지털)\n15:15\n"
            "엑셀 예매\n푸터"
        )
        result = monitor.summarize(monitor.region_for(body, self.day), self.target)
        self.assertEqual(result["visible_showtimes"], 5)
        self.assertEqual([x["time"] for x in result["matching_showtimes"]], ["13:10", "18:25"])
        self.assertTrue(result["target_title_displayed"])
        self.assertFalse(result["booking_open_proven"])
        self.assertFalse(result["seat_evidence"])

    def test_no_positive_without_associated_time(self):
        text = "8층 6관\n너의 이름은.(디지털)\n8층 7관\n다른 영화(디지털)\n19:30"
        result = monitor.summarize(text, self.target)
        self.assertFalse(result["target_title_displayed"])
        self.assertEqual(result["visible_showtimes"], 1)
        self.assertFalse(monitor.summarize("", self.target)["target_title_displayed"])

    def test_wrong_date_rejected(self):
        body = f"{monitor.date_label(self.day + timedelta(days=1))}\n19:30\n엑셀 예매"
        with self.assertRaises(ValueError):
            monitor.region_for(body, self.day)

    def memory_ledger(self):
        class MemoryLedger:
            def __init__(self, cfg):
                self.files = {"config.json": ("cfg", copy.deepcopy(cfg))}
                self.seq = 0

            def read(self, path):
                return copy.deepcopy(self.files.get(path))

            def write(self, path, data, sha=None):
                old = self.files.get(path)
                if (old[0] if old else None) != sha:
                    return None
                self.seq += 1
                new_sha = str(self.seq)
                self.files[path] = (new_sha, copy.deepcopy(data))
                return new_sha
        return MemoryLedger(self.cfg)

    def test_live_parser_control_requires_associated_row(self):
        region = "이전\n다음\n6층 1관(SCREENX)\n어벤져스: 둠스데이(ScreenX)\n09:40\n12:45"
        self.assertEqual(monitor.positive_control(region)["title"], "어벤져스: 둠스데이(ScreenX)")
        self.assertFalse(monitor.positive_control(region)["booking_open_proven"])
        with self.assertRaises(ValueError):
            monitor.positive_control("09:40\n12:45")

    def test_multi_target_and_date_range(self):
        today = self.day - timedelta(days=3)
        other = dict(self.target, id="other", label="다른 영화",
                     date_range={"start": today.strftime("%Y%m%d"),
                                 "end": (today + timedelta(days=10)).strftime("%Y%m%d")})
        items = monitor.targets_for({"targets": [self.target, other]}, today)
        self.assertEqual(len(items), 9)
        self.assertEqual(len({d for _, d in items}), 8)
        self.assertEqual(items[-1][1], today + timedelta(days=7))
        self.assertEqual(monitor.targets_for({"targets": [self.target, self.target]}, today), [])

    def test_screen_filter_matches_real_hall_not_substring(self):
        region = (
            "8층 9관 [IMAX]\n너의 이름은.(IMAX)\n18:00\n"
            "8층 11관\n너의 이름은.(디지털)\n19:00\n"
            "6층 1관\n너의 이름은.(디지털)\n20:00"
        )
        self.target["screen_keywords"] = ["아이맥스"]
        result = monitor.summarize(region, self.target)
        self.assertEqual([x["time"] for x in result["matching_showtimes"]], ["18:00"])
        self.target["screen_keywords"] = ["1관"]
        self.assertEqual([x["time"] for x in monitor.summarize(region, self.target)["matching_showtimes"]], ["20:00"])

    def test_notify_new_showtimes_not_seat_or_alias_changes(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        result["observed_at"] = "TEST"
        ledger = self.memory_ledger()
        req = Mock()
        req.exceptions = requests.exceptions
        req.post.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": MID})
        req.get.side_effect = lambda *args, **kw: SimpleNamespace(
            status_code=200, json=lambda: {"id": MID, "content": req.post.call_args.kwargs["json"]["content"]})
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "delivered_verified")
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "already_claimed_or_conflict")
        newer = monitor.summarize("8층 6관\n너의 이름은. 4K 리마스터링(디지털)\n18:00\n21:00", self.target)
        newer["observed_at"] = "TEST2"
        self.assertEqual(monitor.notify(self.target, self.day, newer, ledger, req, WEBHOOK), "delivered_verified")
        self.assertEqual(req.post.call_count, 2)
        payload = req.post.call_args.kwargs["json"]
        self.assertIn("상영시간표 발견", payload["content"])
        self.assertIn("실제 예매 오픈은 확인되지 않았습니다", payload["content"])
        self.assertIn("8층 6관 21:00", payload["content"])
        self.assertNotIn("18:00", payload["content"])
        record = ledger.read(monitor.marker_path(self.target, self.day))[1]
        self.assertFalse(record["booking_open_proven"])
        self.assertEqual(len(record["claimed_session_keys"]), 2)
        self.assertNotIn("discord_message_id", record)
        self.assertNotIn(MID, str(record))
        self.assertTrue(record["message_readback_verified"])
        self.assertEqual(req.get.call_count, 2)
        self.assertFalse(req.post.call_args.kwargs["allow_redirects"])

    def test_target_disabled_or_replaced_no_send(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        ledger = self.memory_ledger()
        req = Mock()
        ledger.files["config.json"] = ("cfg2", {"targets": []})
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "target_changed_no_alert")
        ledger.files["config.json"] = ("cfg3", {"targets": [dict(self.target, label="다른 작품")]})
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "target_changed_no_alert")
        req.post.assert_not_called()

    def test_ambiguous_date_and_no_signal_no_send(self):
        ledger, req = self.memory_ledger(), Mock()
        result = monitor.result_for(self.target, self.day, "8층 6관\n너의 이름은.(디지털)\n18:00", True, "TEST")
        self.assertEqual(result["status"], "ambiguous_date_unconfirmed")
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "not_eligible")
        self.assertEqual(monitor.notify(self.target, self.day, monitor.summarize("", self.target),
                                        ledger, req, WEBHOOK), "not_eligible")
        req.post.assert_not_called()

    def test_rate_limit_releases_only_batch_and_respects_backoff(self):
        ledger, req = self.memory_ledger(), Mock()
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        result["observed_at"] = "TEST"
        req.post.return_value = SimpleNamespace(status_code=429, headers={"Retry-After": "3600"})
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "rate_limited")
        path = monitor.marker_path(self.target, self.day)
        sha, record = ledger.read(path)
        self.assertEqual(record["claimed_session_keys"], [])
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "rate_limit_backoff")
        self.assertEqual(req.post.call_count, 1)
        record["retry_not_before"] = (datetime.now(monitor.KST) - timedelta(seconds=1)).isoformat()
        ledger.write(path, record, sha)
        req.post.return_value = SimpleNamespace(status_code=204)
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "accepted_unverified_no_retry")
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "already_claimed_or_conflict")

    def test_unverified_and_ambiguous_never_replay(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        result["observed_at"] = "TEST"
        for scenario, expected in [
            ("malformed", "accepted_unverified_no_retry"),
            ("mismatch", "acknowledged_readback_unverified_no_retry"),
            ("get_timeout", "acknowledged_readback_unverified_no_retry"),
            ("post_timeout", "uncertain_no_retry"),
        ]:
            with self.subTest(scenario=scenario):
                ledger, req = self.memory_ledger(), Mock()
                req.exceptions = requests.exceptions
                req.post.return_value = SimpleNamespace(
                    status_code=200, json=lambda: {"id": "" if scenario == "malformed" else MID})
                req.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": MID, "content": "wrong"})
                if scenario == "get_timeout":
                    req.get.side_effect = requests.exceptions.ReadTimeout
                if scenario == "post_timeout":
                    req.post.side_effect = requests.exceptions.ReadTimeout
                self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), expected)
                self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "already_claimed_or_conflict")
                req.post.assert_called_once()
                self.assertNotIn(MID, str(ledger.read(monitor.marker_path(self.target, self.day))))

    def test_invalid_webhook_never_claims_or_sends(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        ledger, req = self.memory_ledger(), Mock()
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, "https://evil.example/api/webhooks/12/x"), "webhook_invalid")
        self.assertIsNone(ledger.read(monitor.marker_path(self.target, self.day)))
        req.post.assert_not_called()

    def test_preserves_legacy_claim_and_cas_conflict(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        result["observed_at"] = "TEST"
        ledger, req = self.memory_ledger(), Mock()
        path = monitor.marker_path(self.target, self.day)
        ledger.write(path, {"delivery": "delivered"})
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "legacy_claim_preserved")
        ledger = self.memory_ledger()
        ledger.write = Mock(return_value=None)
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, WEBHOOK), "already_claimed_or_conflict")
        req.post.assert_not_called()

    def test_shared_collection_one_sweep_for_many_targets(self):
        today = datetime.now(monitor.KST).date()
        other = dict(self.target, id="other", label="다른 영화")
        cfg = {"targets": [self.target, other]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            with patch.object(monitor, "OUTPUT", path), patch.object(monitor.Path, "read_text", return_value=__import__("json").dumps(cfg)), \
                    patch.object(monitor, "collect_regions", return_value={self.day: ("8층 6관\n너의 이름은.(디지털)\n18:00", False)}) as collect, \
                    patch("sys.argv", ["kobis_schedule_monitor.py"]):
                monitor.main()
                collect.assert_called_once_with("CGV 울산삼산", today, [self.day])
            import json
            data = json.loads(path.read_text())
            self.assertEqual(len(data["results"]), 2)
            self.assertTrue(next(p for p in data["results"] if p["target_id"] == self.target["id"])["target_title_displayed"])
            self.assertFalse(next(p for p in data["results"] if p["target_id"] == "other")["target_title_displayed"])


if __name__ == "__main__":
    unittest.main()
