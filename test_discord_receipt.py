import copy
from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import requests

from discord_receipt import post_waited, public_receipt, readback_message, valid_webhook
from verify_kobis_delivery_live import CLAIM, make_diagnostic, send_once

WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/test-only"
MID = "123456789012345679"
REGION = "6층 1관(SCREENX)\n실제 데이터 모의 입력(ScreenX)\n15:20\n18:25"


class MemoryLedger:
    def __init__(self):
        self.files = {}
        self.n = 0

    def read(self, path):
        return copy.deepcopy(self.files.get(path))

    def write(self, path, data, sha=None):
        existing = self.files.get(path)
        if (existing[0] if existing else None) != sha:
            return None
        self.n += 1
        new_sha = str(self.n)
        self.files[path] = (new_sha, copy.deepcopy(data))
        return new_sha


class ReceiptTests(unittest.TestCase):
    def client(self):
        req = Mock()
        req.exceptions = requests.exceptions
        return req

    def test_server_wait_and_message_id_not_disclosed(self):
        c = self.client()
        c.post.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": MID})
        _, rec = post_waited(c, WEBHOOK, {"content": "test"})
        self.assertTrue(rec["message_confirmed"])
        self.assertEqual(rec["message_id"], MID)
        self.assertNotIn("message_id", public_receipt(rec))
        self.assertFalse(c.post.call_args.kwargs["allow_redirects"])
        self.assertEqual(c.post.call_args.kwargs["params"], {"wait": "true"})

    def test_204_not_message_proof(self):
        c = self.client()
        c.post.return_value = SimpleNamespace(status_code=204)
        _, rec = post_waited(c, WEBHOOK, {"content": "test"})
        self.assertFalse(rec["message_confirmed"])

    def test_readback_checks_both_id_and_content(self):
        c = self.client()
        c.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": MID, "content": "actual"})
        self.assertTrue(readback_message(c, WEBHOOK, MID, "actual")["message_readback_verified"])
        self.assertFalse(readback_message(c, WEBHOOK, MID, "wrong")["message_readback_verified"])

    def test_webhook_host_and_path_validation(self):
        self.assertTrue(valid_webhook(WEBHOOK))
        self.assertFalse(valid_webhook("https://evil.example/api/webhooks/12/token"))
        self.assertFalse(valid_webhook("https://discord.com:123/api/webhooks/12/token"))
        self.assertFalse(valid_webhook("https://discord.com@evil.example/api/webhooks/12/token"))

    def test_live_diagnostic_no_booking_claim_and_one_send(self):
        content, evidence = make_diagnostic(REGION, date(2026,12,29), "TEST")
        self.assertTrue(evidence["actual_schedule_detected"])
        self.assertFalse(evidence["booking_open_proven"])
        self.assertIn("실제 예매 오픈 알림 아님", content)
        self.assertIn("15:20", content)
        c = self.client()
        c.post.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": MID})
        c.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"id": MID, "content": content})
        ledger = MemoryLedger()
        result = send_once(c, ledger, WEBHOOK, content, evidence)
        self.assertEqual(result["status"], "message_verified")
        self.assertTrue(result["message_readback_verified"])
        self.assertNotIn(MID, str(ledger.read(CLAIM)))
        self.assertEqual(send_once(c, ledger, WEBHOOK, content, evidence)["status"], "previous_claim_preserved")
        c.post.assert_called_once()

    def test_ambiguous_post_never_duplicates(self):
        content, evidence = make_diagnostic(REGION, date(2026,12,29), "TEST")
        c = self.client()
        c.post.side_effect = requests.exceptions.ReadTimeout
        ledger = MemoryLedger()
        self.assertEqual(send_once(c, ledger, WEBHOOK, content, evidence)["status"], "post_outcome_uncertain_no_retry")
        self.assertEqual(send_once(c, ledger, WEBHOOK, content, evidence)["status"], "previous_claim_preserved")
        c.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
