"""Engineering store: WAL schema, recovery, journal, metrics."""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(self._tmp.name)
        self.addCleanup(self.store.close)

    def test_layout_and_monotonic_events(self):
        self.assertTrue(os.path.isfile(os.path.join(self._tmp.name, "jobs.db")))
        for name in ("workspaces", "checkpoints", "receipts"):
            self.assertTrue(os.path.isdir(os.path.join(self._tmp.name, name)))
        job_id = self.store.create_job("goal")
        s1 = self.store.add_event(job_id, "a")
        s2 = self.store.add_event(job_id, "b")
        self.assertLess(s1, s2)
        seqs = [e["seq"] for e in self.store.list_events(job_id)]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), len(seqs))

    def test_expired_lease_recovery_interrupts(self):
        job_id = self.store.create_job("crash me")
        self.store.set_status(job_id, "running")
        self.assertTrue(self.store.acquire_lease(job_id, "w1", ttl_s=-1))
        report = self.store.recover()
        self.assertIn(job_id, report["interrupted_jobs"])
        self.assertEqual(self.store.get_job(job_id)["status"], "interrupted")
        # Reconcilable: a fresh lease can be taken for an explicit resume.
        self.assertTrue(self.store.acquire_lease(job_id, "w2", ttl_s=60))

    def test_started_journal_becomes_unknown_not_replayed(self):
        job_id = self.store.create_job("journal")
        row, created = self.store.journal_start(
            job_id, "edit_file", {"path": "a.txt"}, "key-1", idempotent=False)
        self.assertTrue(created)
        report = self.store.recover()
        self.assertEqual(len(report["unknown_tools"]), 1)
        self.assertFalse(report["unknown_tools"][0]["idempotent"])
        again, created2 = self.store.journal_start(
            job_id, "edit_file", {"path": "a.txt"}, "key-1", idempotent=False)
        self.assertFalse(created2)
        self.assertEqual(again["status"], "unknown")

    def test_finished_journal_result_reused(self):
        job_id = self.store.create_job("journal2")
        self.store.journal_start(job_id, "write_file", {}, "key-2",
                                 idempotent=True)
        self.store.journal_finish("key-2", {"ok": True, "path": "x"})
        row = self.store.journal_get("key-2")
        self.assertEqual(row["status"], "finished")
        self.assertEqual(json.loads(row["result_json"])["path"], "x")
        self.assertTrue(row["result_hash"])

    def test_approval_one_use_digest_and_expiry(self):
        job_id = self.store.create_job("approve")
        approval = self.store.create_approval(
            job_id, "digest-1", tool="ssh_run", category="host_privileged",
            target="host1", ttl_s=60)
        ok, _ = self.store.consume_approval(approval["id"], "digest-1")
        self.assertFalse(ok)  # not yet approved
        self.store.decide_approval(approval["id"], approved=True)
        ok, _ = self.store.consume_approval(approval["id"], "wrong")
        self.assertFalse(ok)
        ok, _ = self.store.consume_approval(approval["id"], "digest-1",
                                            job_id=job_id, target="host1")
        self.assertTrue(ok)
        ok, reason = self.store.consume_approval(approval["id"], "digest-1")
        self.assertFalse(ok)
        self.assertIn("already used", reason)
        expired = self.store.create_approval(job_id, "digest-2", ttl_s=-5)
        self.store.decide_approval(expired["id"], approved=True)
        ok, reason = self.store.consume_approval(expired["id"], "digest-2")
        self.assertFalse(ok)
        self.assertIn("expired", reason)

    def test_metrics_tokens_per_verified_completion(self):
        job_id = self.store.create_job("metrics")
        self.store.record_usage(job_id, provider="local", model="m",
                                prompt_tokens=100, completion_tokens=50,
                                total_tokens=150, cost=0.03,
                                retrieved_bytes=500, compaction_count=2,
                                routing_reason="local-first")
        self.store.set_status(job_id, "verified_complete")
        metrics = self.store.metrics(job_id)
        self.assertEqual(metrics["verified_completions"], 1)
        self.assertEqual(metrics["tokens_per_verified_completion"], 150.0)
        self.assertAlmostEqual(metrics["cost_per_verified_completion"], 0.03)
        self.assertEqual(metrics["retrieved_bytes"], 500)
        self.assertEqual(metrics["compaction_count"], 2)
        self.assertIn("receipt_verification_rate", metrics)
        self.assertIn("unauthorized_action_denials", metrics)
        self.assertIn("recovery_interruptions", metrics)

    def test_unknown_usage_stays_none(self):
        job_id = self.store.create_job("unknown-usage")
        self.store.record_usage(job_id, provider="x", model="y")
        totals = self.store.usage_totals(job_id)
        self.assertIsNone(totals["total_tokens"])
        self.assertIsNone(totals["cost"])


if __name__ == "__main__":
    unittest.main()
