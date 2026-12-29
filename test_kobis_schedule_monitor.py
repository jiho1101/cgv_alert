import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import kobis_schedule_monitor as monitor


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

    def test_notify_once_only_and_label(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        result["observed_at"] = "TEST"
        ledger = Mock()
        ledger.read.return_value = ("config-sha", self.cfg)
        ledger.claim.side_effect = ["claim-sha", None]
        ledger.write.return_value = "done-sha"
        req = Mock()
        req.post.return_value = SimpleNamespace(status_code=200)
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, "fake"), "delivered")
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, "fake"), "already_claimed_or_conflict")
        req.post.assert_called_once()
        payload = req.post.call_args.kwargs["json"]
        self.assertIn("상영시간표 발견", payload["content"])
        self.assertIn("실제 예매 오픈은 확인되지 않았습니다", payload["content"])
        self.assertIn("8층 6관 18:00", payload["content"])
        self.assertFalse(ledger.write.call_args.args[1]["booking_open_proven"])

    def test_target_disabled_no_send(self):
        result = monitor.summarize("8층 6관\n너의 이름은.(디지털)\n18:00", self.target)
        ledger = Mock()
        ledger.read.return_value = ("config-sha", {"targets": []})
        req = Mock()
        self.assertEqual(monitor.notify(self.target, self.day, result, ledger, req, "fake"), "target_changed_no_alert")
        req.post.assert_not_called()

    def test_no_signal_no_send(self):
        ledger, req = Mock(), Mock()
        self.assertEqual(monitor.notify(self.target, self.day, monitor.summarize("", self.target),
                                        ledger, req, "fake"), "not_eligible")
        ledger.claim.assert_not_called()
        req.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
