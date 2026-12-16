"""Phase A.1 worker-backend tests: the hosted Mya agent under
console policy/budgets/receipts, with the console verifier
authoritative."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from hub.engineering import worker_backends
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store

AGENT_PRESENT = os.path.isdir(worker_backends.agent_dir())


def agent_protocol_provider():
    """Callable provider speaking the Mya agent text protocol:
    first a shell tool call creating result.txt, then a final
    answer. Also answers console planner/agent requests with a
    plain final message (no tool calls)."""
    state = {"agent_calls": 0}

    def provider(request):
        messages = request.get("messages") or []
        system = ""
        for m in messages:
            if m.get("role") == "system":
                system = m.get("content") or ""
                break
        usage = {"prompt_tokens": 50, "completion_tokens": 20,
                 "total_tokens": 70}
        if "tool" in system.lower() and "shell" in system:
            state["agent_calls"] += 1
            if state["agent_calls"] == 1:
                import json as _json
                content = "```json\n" + _json.dumps({
                    "tool": "shell",
                    "args": {"command":
                             "python3 -c \"open('result.txt','w')"
                             ".write('worker-done')\""}}) + "\n```"
            else:
                content = "Created result.txt with worker-done."
            return {"message": {"role": "assistant",
                                "content": content},
                    "usage": usage, "provider": "scripted",
                    "model": "scripted-1"}
        return {"message": {"role": "assistant",
                            "content": "Done."},
                "usage": usage, "provider": "scripted",
                "model": "scripted-1"}

    return provider


@unittest.skipUnless(AGENT_PRESENT, "Mya agent checkout required")
class MyaWorkerBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ceti-worker-test-")
        self.store = Store(os.path.join(self.tmp, "autonomy"))
        self.addCleanup(self.store.close)
        self.runtime = Runtime(
            self.store,
            data_dir=os.path.join(self.tmp, "regula-data"),
            provider=agent_protocol_provider())

    def test_delegation_executes_in_sandbox_and_verifies(self):
        job_id = self.runtime.create_job(
            "Create result.txt containing worker-done",
            criteria=["file:result.txt",
                      "contains:result.txt:worker-done", "receipt"],
            plan_with_provider=False)
        job = self.runtime.store.get_job(job_id)
        tasks = self.runtime.store.list_tasks(job_id)
        agent_task = next(t for t in tasks if not t.get("kind"))
        result = self.runtime.delegate_to_worker(
            job_id, agent_task["id"],
            "Create result.txt containing the text worker-done",
            max_calls=6)
        self.assertEqual(result["status"], "completed_claim",
                         result)
        self.assertFalse(result["verified"])
        workspace = job["workspace"]
        with open(os.path.join(workspace, "result.txt")) as f:
            self.assertEqual(f.read(), "worker-done")
        # Worker actions were receipted by the console.
        import json as _json
        receipts = self.runtime.store.list_receipts(job_id)
        worker_receipts = [
            r for r in receipts
            if str(_json.loads(r["payload_json"]).get("tool", ""))
            .startswith("worker:")]
        self.assertTrue(worker_receipts, receipts)
        # Usage flowed into mission accounting.
        job_after = self.runtime.store.get_job(job_id)
        self.assertGreaterEqual(int(job_after["calls"]), 1)
        # The console verifier — not the worker claim — decides.
        from hub.engineering import verifier
        outcome = verifier.verify_criteria(
            self.store, job_id, workspace, agent_task["criteria"],
            task_id=agent_task["id"],
            data_dir=self.runtime.data_dir)
        self.assertTrue(outcome["verified"], outcome)

    def test_worker_budget_slice_enforced(self):
        job_id = self.runtime.create_job(
            "Anything", criteria=["receipt"],
            plan_with_provider=False)
        tasks = self.runtime.store.list_tasks(job_id)
        result = self.runtime.delegate_to_worker(
            job_id, tasks[0]["id"], "Create result.txt",
            max_calls=1)
        # One call: the agent makes its tool call but cannot
        # finish the loop within the slice; status must not be
        # a verified completion either way.
        self.assertIn(result["status"],
                      ("completed_claim", "failed",
                       "budget_exhausted"))
        self.assertLessEqual(result["usage"]["calls"], 1)

    def test_unknown_backend_rejected(self):
        job_id = self.runtime.create_job(
            "Anything", criteria=["receipt"],
            plan_with_provider=False)
        tasks = self.runtime.store.list_tasks(job_id)
        result = self.runtime.delegate_to_worker(
            job_id, tasks[0]["id"], "x", backend_name="nope")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
