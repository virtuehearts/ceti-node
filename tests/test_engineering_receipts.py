"""Engineering receipts: signed, idempotent, tamper-evident."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub import regula
from hub.engineering import receipts
from hub.engineering.store import Store


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")
        os.makedirs(self.data_dir)
        self.job_id = self.store.create_job("receipts")

    def _issue(self, key="key-1"):
        return receipts.issue_receipt(
            self.store, self.data_dir, self.job_id, key,
            tool="write_file", step=1, provider="local", model="m",
            policy_decision={"allowed": True, "category": "workspace_write"},
            exit_status="ok", artifact_hashes=["a" * 64])

    def test_issue_and_verify(self):
        receipt, created = self._issue()
        self.assertTrue(created)
        self.assertTrue(receipt["ledger_event_hash"])
        self.assertTrue(receipt["ledger_signature"])
        payload = json.loads(receipt["payload_json"])
        self.assertEqual(payload["agent_identity"], receipt["node_id"])
        self.assertEqual(payload["provider"], "local")
        ok, detail = receipts.verify_receipt(self.store, self.data_dir,
                                             receipt_id=receipt["id"])
        self.assertTrue(ok, detail)
        self.assertTrue(os.path.isfile(os.path.join(
            self.store.receipts_dir, self.job_id, "key-1.json")))

    def test_duplicate_prevented(self):
        first, _ = self._issue()
        _ok, height_before, _err = regula.verify(self.data_dir)
        second, created = self._issue()
        self.assertFalse(created)
        self.assertEqual(first["id"], second["id"])
        _ok, height_after, _err = regula.verify(self.data_dir)
        self.assertEqual(height_before, height_after)

    def test_db_tamper_detected(self):
        receipt, _ = self._issue()
        conn = sqlite3.connect(self.store.db_path)
        payload = json.loads(receipt["payload_json"])
        payload["tool"] = "ssh_run"
        conn.execute("UPDATE receipts SET payload_json=? WHERE id=?",
                     (json.dumps(payload, sort_keys=True), receipt["id"]))
        conn.commit()
        conn.close()
        ok, detail = receipts.verify_receipt(self.store, self.data_dir,
                                             receipt_id=receipt["id"])
        self.assertFalse(ok)
        self.assertIn("tampering", detail)

    def test_ledger_tamper_detected(self):
        receipt, _ = self._issue()
        ledger_path = regula.ledger_path(self.data_dir)
        with open(ledger_path) as f:
            events = json.load(f)
        events[-1]["detail"] = "forged"
        with open(ledger_path, "w") as f:
            json.dump(events, f)
        ok, _detail = receipts.verify_receipt(self.store, self.data_dir,
                                              receipt_id=receipt["id"])
        self.assertFalse(ok)

    def test_verify_all_verifies_ledger_once(self):
        # Regression: verify_all used to re-verify the whole
        # regula chain per receipt (O(receipts x chain)), making
        # /verify take tens of seconds. The chain is verified
        # and loaded once per batch now.
        from unittest.mock import patch
        from hub import regula
        self._issue("k1")
        self._issue("k2")
        self._issue("k3")
        real_verify = regula.verify
        calls = []

        def counting_verify(path):
            calls.append(path)
            return real_verify(path)

        with patch("hub.regula.verify",
                   side_effect=counting_verify):
            result = receipts.verify_all(self.store, self.data_dir)
        self.assertEqual(result["verified"], 3)
        self.assertEqual(len(calls), 1)

    def test_verify_all_rate(self):
        self._issue("k1")
        self._issue("k2")
        result = receipts.verify_all(self.store, self.data_dir)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["verified"], 2)
        self.assertEqual(result["rate"], 1.0)
        metrics = self.store.metrics(self.job_id)
        self.assertEqual(metrics["receipt_verification_rate"], 1.0)

    def test_verify_all_returns_ledger_snapshot(self):
        # The snapshot verdict (ok/height/error) rides along so
        # bridge.verify need not re-verify the chain for height.
        self._issue("k1")
        self._issue("k2")
        result = receipts.verify_all(self.store, self.data_dir)
        ok, height, _err = regula.verify(self.data_dir)
        self.assertTrue(ok)
        self.assertEqual(result["ledger"],
                         {"ok": True, "height": height, "error": ""})

    def test_verify_all_ledger_snapshot_reports_tamper(self):
        self._issue("k1")
        ledger_path = regula.ledger_path(self.data_dir)
        with open(ledger_path) as f:
            events = json.load(f)
        events[-1]["detail"] = "forged"
        with open(ledger_path, "w") as f:
            json.dump(events, f)
        result = receipts.verify_all(self.store, self.data_dir)
        self.assertFalse(result["ledger"]["ok"])
        self.assertIn("bad signature", result["ledger"]["error"])
        self.assertEqual(result["verified"], 0)
        self.assertEqual(len(result["failures"]), 1)

    def test_verify_all_no_receipts_still_reports_ledger(self):
        result = receipts.verify_all(self.store, self.data_dir,
                                     job_id="no-such-job")
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["ledger"],
                         {"ok": True, "height": 0, "error": ""})


if __name__ == "__main__":
    unittest.main()
