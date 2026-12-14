"""Predictive routing: estimator, backfill, calibration, and
runtime routing (reasoner-first, sparse fallback, backup
approval approve/deny, privacy gate, flag-off inert)."""
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import embeddings, predictive, router as _router
from hub.engineering.policy import CapabilityProfile
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store


class FakeEmbedder(embeddings.EmbeddingClient):
    """Deterministic bag-of-words embedder (cosine ~ word overlap)."""

    def __init__(self, dims=128, down=False):
        super().__init__(endpoint="fake://embed", timeout=1,
                         cooldown_s=60)
        self.dims = dims
        self.down = down

    def _vec(self, text):
        vec = [0.0] * self.dims
        for word in re.findall(r"[a-z0-9]+", str(text).lower()):
            bucket = int(hashlib.md5(word.encode()).hexdigest(), 16) \
                % self.dims
            vec[bucket] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed(self, texts):
        if self.down:
            self.failures += 1
            self._down_until = 1e18
            return None
        import time
        self._last_ok_at = time.time()
        return [self._vec(t) for t in texts]


def _tool_message(name, args, cid):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def _final(text):
    return {"role": "assistant", "content": text}


class ScriptedTransport:
    """Router transport: worker always claims done without work;
    reasoner/cloud execute the fix sequence."""

    def __init__(self):
        self.calls = []  # (profile_name, has_tools)
        self._counts = {}

    def __call__(self, profile, payload):
        self.calls.append((profile.name, bool(payload.get("tools"))))
        n = self._counts.get(profile.name, 0)
        self._counts[profile.name] = n + 1
        if profile.name == "worker-local":
            message = _final("Done.")
        else:
            sequence = [
                _tool_message("read_file", {"path": "calc.py"}, "r1"),
                _tool_message("edit_file",
                              {"path": "calc.py",
                               "old_text": "return a - b",
                               "new_text": "return a + b"}, "e1"),
                _final("Fixed calc.py."),
            ]
            message = sequence[min(n, len(sequence) - 1)]
        return {"choices": [{"message": message}],
                "usage": {"prompt_tokens": 100,
                          "completion_tokens": 20,
                          "total_tokens": 120}}

    def tool_profiles(self):
        return [name for name, has_tools in self.calls if has_tools]


def make_router(transport, with_reasoner=True, with_cloud=False):
    profiles = [_router.ProviderProfile(
        "worker-local", "http://127.0.0.1:1/v1", "worker-1b",
        kind="local_llama", external=False, allow_private_data=True,
        priority=0, role="worker", context_limit=8192)]
    if with_reasoner:
        profiles.append(_router.ProviderProfile(
            "reasoner-local", "http://127.0.0.1:2/v1", "reasoner-3b",
            kind="local_llama", external=False,
            allow_private_data=True, priority=1, role="reasoner",
            context_limit=8192))
    if with_cloud:
        profiles.append(_router.ProviderProfile(
            "cloud-x", "https://example.invalid/v1", "cloud-model",
            kind="openai_compat", external=True,
            allow_private_data=True, allow_escalation_target=True,
            priority=2, role="reasoner", context_limit=32768,
            price_prompt_per_1k=0.001,
            price_completion_per_1k=0.002))
    return _router.Router(profiles=profiles, transport=transport,
                          stream=False)


class EstimatorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.engine = predictive.PredictiveEngine(
            self.store, client=FakeEmbedder())

    def _seed(self, title, model, success, i):
        job = {"id": "seed-%s-%d" % (model, i),
               "goal": "fix calc.py add function"}
        task = {"id": "seed-task-%s-%d" % (model, i),
                "title": title, "description": "",
                "complexity": "normal",
                "criteria": [{"type": "file_contains"}]}
        ok = self.engine.record_outcome(
            job, task, success, model,
            reason="" if success else "verification failed")
        self.assertTrue(ok)

    def test_estimate_with_evidence(self):
        for i in range(4):
            self._seed("fix calc.py add function attempt %d" % i,
                       "worker-1b", False, i)
            self._seed("fix calc.py add function attempt %d" % i,
                       "reasoner-3b", True, i)
        task = {"title": "fix calc.py add function",
                "description": "", "complexity": "normal",
                "criteria": [{"type": "file_contains"}]}
        pred = self.engine.predict("fix calc.py add function", task)
        self.assertTrue(pred["confident"], pred)
        self.assertGreaterEqual(pred["neighbor_count"], 6)
        worker_p, worker_n = self.engine.estimate_for(pred,
                                                      "worker-1b")
        reasoner_p, _n = self.engine.estimate_for(pred,
                                                  "reasoner-3b")
        self.assertEqual(worker_p, 0.0)
        self.assertEqual(worker_n, 4)
        self.assertEqual(reasoner_p, 1.0)
        text = self.engine.evidence_text(
            pred, ["worker-1b", "reasoner-3b"])
        self.assertIn("failed on worker-1b", text)
        self.assertIn("succeeded on reasoner-3b", text)
        self.assertTrue(pred["neighbors"])

    def test_sparse_neighborhood_low_confidence(self):
        self._seed("fix calc.py add function", "worker-1b", False, 0)
        task = {"title": "fix calc.py add function",
                "description": "", "complexity": "normal",
                "criteria": []}
        pred = self.engine.predict("fix calc.py add function", task)
        self.assertFalse(pred["confident"])
        p, n = self.engine.estimate_for(pred, "worker-1b")
        self.assertIsNone(p)
        self.assertEqual(n, 1)

    def test_down_server_predicts_low_confidence(self):
        engine = predictive.PredictiveEngine(
            self.store, client=FakeEmbedder(down=True))
        pred = engine.predict("anything", {"title": "x"})
        self.assertFalse(pred["confident"])
        self.assertEqual(pred["server"], "down")

    def test_record_outcome_skips_deterministic(self):
        ok = self.engine.record_outcome(
            {"id": "j", "goal": "g"},
            {"id": "t", "title": "detect host", "kind": "detect_host"},
            True, "worker-1b")
        self.assertFalse(ok)
        self.assertEqual(
            self.store.count_embeddings("outcome"), 0)

    def test_backfill_from_existing_jobs(self):
        job_id = self.store.create_job(
            "fix calc.py add function", project_path="",
            config={})
        task_id = self.store.create_task(
            job_id, "fix calc.py add function",
            criteria=[{"type": "file_contains", "path": "calc.py",
                       "text": "x"}])
        self.store.update_task(task_id, status="verified_complete")
        self.store.record_usage(
            job_id, provider="worker-local", model="worker-1b",
            prompt_tokens=10, completion_tokens=5, total_tokens=15,
            task_id=task_id)
        # Deterministic task must be skipped.
        det_id = self.store.create_task(job_id, "detect host",
                                        kind="detect_host")
        self.store.update_task(det_id, status="verified_complete")
        counts = self.engine.backfill_outcomes()
        self.assertEqual(counts["indexed"], 1, counts)
        counts2 = self.engine.backfill_outcomes()
        self.assertEqual(counts2["indexed"], 0)
        self.assertEqual(counts2["existing"], 1)

    def test_calibration_buckets(self):
        pid = self.store.add_prediction(
            "job1", "task1", model="worker-1b", p_success=0.1,
            confidence="adequate")
        self.store.resolve_prediction("task1", False,
                                      outcome_status="reported")
        pid2 = self.store.add_prediction(
            "job1", "task2", model="worker-1b", p_success=0.9,
            confidence="adequate")
        self.store.resolve_prediction("task2", True,
                                      outcome_status="verified_complete")
        summary = self.store.calibration_summary()
        self.assertEqual(summary["resolved"], 2)
        self.assertEqual(summary["hit_rate"], 1.0)
        self.assertEqual(summary["buckets"][0]["actual_rate"], 0.0)
        self.assertEqual(summary["buckets"][4]["actual_rate"], 1.0)
        self.assertIsNotNone(pid)
        self.assertIsNotNone(pid2)


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        with open(os.path.join(self.project, "calc.py"), "w") as f:
            f.write("def add(a, b):\n    return a - b\n")
        self.fake = FakeEmbedder()
        self.engine = predictive.PredictiveEngine(self.store,
                                                  client=self.fake)

    def _seed_history(self, worker_failures=4, reasoner_successes=4,
                      cloud_successes=0):
        for i in range(worker_failures):
            self.engine.record_outcome(
                {"id": "seed-w%d" % i,
                 "goal": "fix calc.py add function"},
                {"id": "seed-wt%d" % i,
                 "title": "fix calc.py add function attempt %d" % i,
                 "description": "", "complexity": "normal",
                 "criteria": [{"type": "file_contains"}]},
                False, "worker-1b", reason="verification failed")
        for i in range(reasoner_successes):
            self.engine.record_outcome(
                {"id": "seed-r%d" % i,
                 "goal": "fix calc.py add function"},
                {"id": "seed-rt%d" % i,
                 "title": "fix calc.py add function attempt %d" % i,
                 "description": "", "complexity": "normal",
                 "criteria": [{"type": "file_contains"}]},
                True, "reasoner-3b")
        for i in range(cloud_successes):
            self.engine.record_outcome(
                {"id": "seed-c%d" % i,
                 "goal": "fix calc.py add function"},
                {"id": "seed-ct%d" % i,
                 "title": "fix calc.py add function attempt %d" % i,
                 "description": "", "complexity": "normal",
                 "criteria": [{"type": "file_contains"}]},
                True, "cloud-model")

    def _runtime(self, transport, with_reasoner=True,
                 with_cloud=False, allow_escalation=False):
        router = make_router(transport, with_reasoner=with_reasoner,
                             with_cloud=with_cloud)
        profile = CapabilityProfile(
            allow_escalation=allow_escalation)
        return Runtime(self.store, data_dir=self.data_dir,
                       provider=router, profile=profile,
                       embedding_client=self.fake)

    def _job(self, runtime, **kw):
        return runtime.create_job(
            "fix calc.py add function", project_path=self.project,
            criteria=[{"type": "file_contains", "path": "calc.py",
                       "text": "return a + b"}],
            plan_with_provider=False, **kw)

    def test_predicted_worker_failure_routes_reasoner_first(self):
        self._seed_history()
        transport = ScriptedTransport()
        runtime = self._runtime(transport)
        job_id = self._job(runtime, predictive_routing=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertEqual(transport.tool_profiles()[0],
                         "reasoner-local")
        predictions = self.store.list_predictions(job_id)
        self.assertEqual(len(predictions), 1)
        pred = predictions[0]
        self.assertEqual(pred["decision"], "route_reasoner")
        self.assertEqual(pred["p_success"], 0.0)
        self.assertEqual(pred["outcome"], 1)
        events = [e for e in self.store.list_events(job_id)
                  if e.get("kind") == "predictive_routing"]
        self.assertTrue(events)
        # Outcome indexed for the completed task.
        task_id = [t for t in self.store.list_tasks(job_id)
                   if not t.get("kind")][0]["id"]
        self.assertIsNotNone(self.store.get_embedding(
            "outcome", task_id, job_id=job_id))
        calibration = self.store.calibration_summary()
        self.assertEqual(calibration["resolved"], 1)

    def test_sparse_history_falls_back_to_reactive(self):
        transport = ScriptedTransport()
        runtime = self._runtime(transport)
        job_id = self._job(runtime, predictive_routing=True)
        job = runtime.run_job(job_id)
        # Reactive path: worker first; verification-feedback
        # failures trip the existing escalation to the reasoner.
        self.assertEqual(transport.tool_profiles()[0],
                         "worker-local")
        self.assertIn("reasoner-local", transport.tool_profiles())
        self.assertEqual(job["status"], "verified_complete", job)
        pred = self.store.list_predictions(job_id)[0]
        self.assertEqual(pred["decision"],
                         "reactive_low_confidence")
        self.assertIsNone(pred["p_success"])

    def test_backup_proposal_approve_routes_cloud(self):
        self._seed_history(worker_failures=4, reasoner_successes=0,
                           cloud_successes=3)
        transport = ScriptedTransport()
        runtime = self._runtime(transport, with_reasoner=False,
                                with_cloud=True,
                                allow_escalation=True)
        job_id = self._job(runtime, predictive_routing=True,
                           disclosure_policy="external_ok")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "waiting_approval", job)
        events = [e for e in self.store.list_events(job_id)
                  if e.get("kind") == "predictive_routing"]
        proposed = [e for e in events
                    if (e.get("data") or {}).get("phase")
                    == "backup_proposed"]
        self.assertEqual(len(proposed), 1)
        data = proposed[0]["data"]
        self.assertEqual(data["backup_provider"], "cloud-x")
        self.assertIn("failed on worker-1b", data["evidence"])
        self.assertTrue(data["neighbors"])
        self.assertIsNotNone(data["estimated_cost"])
        approval_id = data["approval_id"]
        approval = self.store.get_approval(approval_id)
        self.assertEqual(approval["category"], "predictive_backup")
        runtime.approve(approval_id, True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertEqual(transport.tool_profiles()[0], "cloud-x")
        pred = self.store.list_predictions(job_id)[0]
        self.assertEqual(pred["decision"], "backup_approved")
        self.assertEqual(pred["routed_provider"], "cloud-x")
        self.assertEqual(pred["outcome"], 1)

    def test_backup_proposal_deny_proceeds_local(self):
        self._seed_history(worker_failures=4, reasoner_successes=0,
                           cloud_successes=3)
        transport = ScriptedTransport()
        runtime = self._runtime(transport, with_reasoner=False,
                                with_cloud=True,
                                allow_escalation=True)
        job_id = self._job(runtime, predictive_routing=True,
                           disclosure_policy="external_ok")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "waiting_approval")
        proposed = [e for e in self.store.list_events(job_id)
                    if e.get("kind") == "predictive_routing"
                    and (e.get("data") or {}).get("phase")
                    == "backup_proposed"]
        runtime.approve(proposed[0]["data"]["approval_id"], False)
        job = runtime.run_job(job_id)
        self.assertNotIn("cloud-x", transport.tool_profiles())
        self.assertEqual(job["status"], "reported", job)
        pred = self.store.list_predictions(job_id)[0]
        self.assertEqual(pred["decision"], "backup_denied")
        self.assertEqual(pred["outcome"], 0)

    def test_privacy_gate_blocks_backup_proposal(self):
        self._seed_history(worker_failures=4, reasoner_successes=0,
                           cloud_successes=3)
        transport = ScriptedTransport()
        runtime = self._runtime(transport, with_reasoner=False,
                                with_cloud=True,
                                allow_escalation=True)
        job_id = self._job(runtime, predictive_routing=True,
                           disclosure_policy="local_only")
        job = runtime.run_job(job_id)
        self.assertNotEqual(job["status"], "waiting_approval")
        self.assertNotIn("cloud-x", transport.tool_profiles())
        pred = self.store.list_predictions(job_id)[0]
        self.assertTrue(
            pred["decision"].startswith("best_local_no_backup"),
            pred["decision"])
        self.assertIn("privacy gate", pred["decision"])

    def test_flag_off_is_inert(self):
        self._seed_history()
        transport = ScriptedTransport()
        runtime = self._runtime(transport)
        job_id = self._job(runtime)  # predictive defaults off
        job = runtime.run_job(job_id)
        self.assertEqual(self.store.list_predictions(job_id), [])
        kinds = [e.get("kind")
                 for e in self.store.list_events(job_id)]
        self.assertNotIn("predictive_routing", kinds)
        self.assertEqual(transport.tool_profiles()[0],
                         "worker-local")
        self.assertEqual(job["status"], "verified_complete", job)

    def test_transport_death_records_no_outcome(self):
        # Transport dead for every profile: retries exhaust.
        # The outcome index and calibration must not count an
        # infrastructure death as a model failure.
        import urllib.error
        self._seed_history()
        outcomes_before = self.store.count_embeddings(
            predictive.OUTCOME_KIND)

        class DeadTransport:
            def __call__(self, profile, payload):
                raise urllib.error.URLError("connection refused")

        runtime = self._runtime(DeadTransport())
        job_id = self._job(runtime, predictive_routing=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "budget_exhausted", job)
        self.assertEqual(job.get("exhausted_dimension"), "retries")
        self.assertEqual(
            self.store.count_embeddings(predictive.OUTCOME_KIND),
            outcomes_before)
        preds = self.store.list_predictions(job_id)
        self.assertTrue(preds)
        for pred in preds:
            self.assertIsNone(pred.get("outcome"), pred)
        kinds = [e.get("kind")
                 for e in self.store.list_events(job_id)]
        self.assertIn("learning_skipped_transport", kinds)


if __name__ == "__main__":
    unittest.main()
