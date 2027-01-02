"""Offline tests only: no real authorization, network, browser, or Discord."""
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock

from cgv_first_party_publisher import CollectorError
from official_direct_source import OfficialDirectSource, settings_from_env
from test_cgv_first_party_publisher import row


class OfficialDirectTests(unittest.TestCase):
    def setUp(self):
        self.day = "20270301"
        self.now = datetime(2027, 1, 3, 1, tzinfo=timezone.utc)
        self.settings = {"permission_reference": "offline-test", "qualification_id": "offline-fixture"}
        self.target = {"theater_code": "0128", "theater_name": "CGV 울산삼산"}
        self.state = {}
        self.policy = Mock(return_value={"status": "public_policy_candidate_only", "crawl_delay_seconds": 0})
        self.browser = Mock()
        self.collect = Mock(return_value=[row(self.day)])

    def make(self):
        return OfficialDirectSource(self.settings, self.state, self.browser,
                                    policy_check=self.policy, collector=self.collect, clock=lambda: self.now)

    def test_disabled_by_default_and_without_all_gates(self):
        env = {}
        for key, value in (("CGV_OFFICIAL_DIRECT_ENABLED", "1"),
                           ("CGV_OFFICIAL_AUTOMATION_AUTHORIZED", "1"),
                           ("CGV_OFFICIAL_AUTHORIZATION_REFERENCE", "offline-test")):
            self.assertIsNone(settings_from_env(env))
            env[key] = value
        self.assertIsNone(settings_from_env(env))
        env["CGV_OFFICIAL_QUALIFICATION_ID"] = "offline-fixture"
        self.assertEqual(settings_from_env(env), self.settings)

    def test_policy_failure_holds_across_runs(self):
        self.policy.return_value = {"status": "policy_unverified", "http_status": 403}
        first = self.make()
        self.assertEqual(first.fetch_page(self.target, self.day)["status"], "official_source_held")
        self.assertTrue(first.guard_changed)
        second = self.make()
        self.assertEqual(second.fetch_page(self.target, self.day)["status"], "official_source_held")
        self.policy.assert_called_once()
        self.browser.assert_not_called()
        self.collect.assert_not_called()

    def test_crawl_delay_not_ignored(self):
        self.policy.return_value["crawl_delay_seconds"] = 3
        self.assertEqual(self.make().fetch_page(self.target, self.day)["status"], "official_source_held")
        self.browser.assert_not_called()

    def test_far_future_page_valid_and_stable_id(self):
        source = self.make()
        response = source.fetch_page(self.target, self.day)
        self.assertEqual(response["status"], "official_direct_observed")
        self.assertEqual(response["origin"], "cgv_first_party")
        self.assertTrue(response["rows"][0]["_bookable"])
        self.assertEqual(response["rows"][0]["schedule_id"], self.day + "01282")
        self.collect.return_value = [row(self.day, frSeatCnt="400")]
        again = source.fetch_page(self.target, self.day)
        self.assertEqual(response["rows"][0]["schedule_id"], again["rows"][0]["schedule_id"])
        self.policy.assert_called_once()

    def test_positive_seats_do_not_override_closed_sale(self):
        self.collect.return_value = [row(self.day, salYn="N")]
        response = self.make().fetch_page(self.target, self.day)
        self.assertEqual(response["status"], "official_direct_observed")
        self.assertFalse(response["rows"][0]["_bookable"])

    def test_empty_unconfirmed(self):
        self.collect.return_value = []
        self.assertEqual(self.make().fetch_page(self.target, self.day)["status"], "empty_unconfirmed")

    def test_wrong_identity_stops(self):
        self.collect.return_value = [row(self.day, siteNo="9999")]
        source = self.make()
        self.assertEqual(source.fetch_page(self.target, self.day)["status"], "official_source_unknown")
        self.assertTrue(source.stopped)
        source.fetch_page(self.target, self.day)
        self.collect.assert_called_once()

    def test_http_restriction_persists_no_retry(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.state.clear()
                self.collect.reset_mock()
                self.collect.side_effect = CollectorError(f"HTTP {status}")
                source = self.make()
                self.assertEqual(source.fetch_page(self.target, self.day)["status"], "official_source_held")
                self.assertEqual(self.make().fetch_page(self.target, self.day)["status"], "official_source_held")
                self.collect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
