"""Engineering verifier: claims never self-verify."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering.store import Store
from hub.engineering import verifier


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.job_id = self.store.create_job("verify")
        self.workspace = os.path.join(self._tmp.name, "ws")
        os.makedirs(self.workspace)

    def _write(self, name, content):
        path = os.path.join(self.workspace, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def test_claim_alone_fails_text_criterion(self):
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "text_contains", "text": "all tests pass"}],
            claim_text="I ran everything and all tests pass, trust me.")
        self.assertFalse(outcome["verified"])
        self.assertIn("insufficient", outcome["results"][0]["detail"])

    def test_no_criteria_cannot_verify(self):
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace, [],
            claim_text="done")
        self.assertFalse(outcome["verified"])

    def test_file_criteria_pass_with_evidence_rows(self):
        self._write("out.txt", "hello verified world\n")
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "file_exists", "path": "out.txt"},
             {"type": "file_contains", "path": "out.txt", "text": "verified"},
             {"type": "file_not_contains", "path": "out.txt", "text": "broken"}])
        self.assertTrue(outcome["verified"])
        evidence = self.store.list_evidence(self.job_id)
        self.assertEqual(len(evidence), 3)
        self.assertTrue(all(e["sha256"] for e in evidence))
        verifications = self.store.list_verifications(self.job_id)
        self.assertTrue(all(v["passed"] for v in verifications))

    def test_command_exit_zero_sandboxed(self):
        ok = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "command_exit_zero",
              "argv": [sys.executable, "-c", "print('hi')"]}])
        self.assertTrue(ok["verified"])
        bad = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "command_exit_zero",
              "argv": [sys.executable, "-c", "raise SystemExit(3)"]}])
        self.assertFalse(bad["verified"])

    def test_text_criterion_with_evidence_file(self):
        self._write("evidence.log", "result: all tests pass\n")
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "text_contains", "text": "all tests pass",
              "evidence_path": "evidence.log"}])
        self.assertTrue(outcome["verified"])

    def test_manual_criterion_needs_stored_approval(self):
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "manual"}])
        self.assertFalse(outcome["verified"])
        approval = self.store.create_approval(self.job_id, "digest-manual")
        self.store.decide_approval(approval["id"], approved=True)
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "operator_approval", "approval_id": approval["id"]}])
        self.assertTrue(outcome["verified"])

    def test_string_criteria_are_normalized_and_verified(self):
        self._write("artifacts/report.md", "all tests pass\n")
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            ["file:artifacts/report.md",
             "contains:artifacts/report.md:tests pass",
             "command:%s -c \"print('ok')\"" % sys.executable])
        self.assertTrue(outcome["verified"])

    def test_malformed_criterion_fails_without_crashing(self):
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "nonsense"}, 17, None])
        self.assertFalse(outcome["verified"])
        self.assertEqual(len(outcome["results"]), 3)

    def test_artifact_hash(self):
        self._write("artifacts/report.md", "report body")
        import hashlib
        sha = hashlib.sha256(b"report body").hexdigest()
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "artifact_hash", "path": "artifacts/report.md",
              "sha256": sha}])
        self.assertTrue(outcome["verified"])
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "artifact_hash", "path": "artifacts/report.md",
              "sha256": "0" * 64}])
        self.assertFalse(outcome["verified"])


if __name__ == "__main__":
    unittest.main()
