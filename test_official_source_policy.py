from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import requests
from official_source_policy import inspect_policy, POLICY_URL


class OfficialPolicyTests(unittest.TestCase):
    def check(self, status, content=""):
        client = Mock()
        client.get.return_value = SimpleNamespace(status_code=status, text=content)
        result = inspect_policy(client)
        client.get.assert_called_once_with(POLICY_URL, timeout=12, allow_redirects=False)
        self.assertEqual(result["automated_schedule_requests_sent"], 0)
        self.assertFalse(result["booking_source_qualified"])
        return result

    def test_refusal_redirect_and_rate_limit_never_retry(self):
        for code in (301, 403, 429, 502):
            with self.subTest(code=code):
                self.assertEqual(self.check(code)["status"], "policy_unverified")

    def test_real_booking_path_not_allowed(self):
        result = self.check(200, "User-agent: *\nDisallow: /cnm/movieBook/")
        self.assertEqual(result["status"], "robots_disallowed")
        self.assertFalse(result["generic_allowed"]["booking"])

    def test_wildcard_refused_even_if_named_agent_permitted(self):
        result = self.check(200, "User-agent: *\nDisallow: /\nUser-agent: CGV-Alert\nAllow: /")
        self.assertEqual(result["status"], "robots_disallowed")

    def test_allowed_policy_does_not_prove_booking(self):
        result = self.check(200, "User-agent: *\nAllow: /")
        self.assertEqual(result["status"], "public_policy_candidate_only")

    def test_invalid_or_html_robots_unverified(self):
        self.assertEqual(self.check(200, "<html>User-agent: *</html>")["status"], "policy_unverified")

    def test_network_error_never_retry(self):
        client = Mock()
        client.get.side_effect = requests.ReadTimeout()
        self.assertEqual(inspect_policy(client)["status"], "policy_unverified")
        client.get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
