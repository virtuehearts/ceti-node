"""Engineering runtime: cycle, pause/resume/cancel, loops, privacy,
compaction, delegation bounds, procedural memory, retrieval."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import context, policy
from hub.engineering.router import PrivacyBlocked, ProviderProfile, Router
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store


def tool_call(name, args, cid="c1"):
    return {"content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def scripted_provider(responses):
    state = {"i": 0, "requests": []}

    def provider(request):
        state["requests"].append(request)
        if "tools" not in request:
            # Planning call: return non-JSON so the deterministic
            # fallback single-task plan (with job criteria) is used.
            return {"message": {"content": "no plan"},
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "mock", "model": "mock-1",
                    "routing_reason": "test planner"}
        i = state["i"]
        state["i"] += 1
        message = responses[min(i, len(responses) - 1)]
        return {"message": message,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15},
                "provider": "mock", "model": "mock-1",
                "routing_reason": "test provider"}
    provider.state = state
    return provider


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "autonomy")
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def make_runtime(self, responses, profile=None):
        provider = scripted_provider(responses)
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider, profile=profile)
        return runtime, provider

    def test_verified_completion_and_procedure(self):
        runtime, _p = self.make_runtime([
            tool_call("write_file", {"path": "out.txt", "content": "verified output\n"}),
            {"content": "Wrote out.txt."},
        ])
        job_id = runtime.create_job(
            "write out.txt",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "verified output"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        procedures = self.store.list_procedures(job_id)
        self.assertEqual(len(procedures), 1)
        metrics = self.store.metrics(job_id)
        self.assertEqual(metrics["verified_completions"], 1)
        self.assertIsNotNone(metrics["tokens_per_verified_completion"])
        self.assertGreater(metrics["receipts_total"], 0)

    def test_deferred_prep_submit_is_prompt_worker_preps(self):
        # E2E friction: submit blocked ~45 s on workspace prep.
        # Deferred create must return with the job queued and
        # unprepped; the worker preps (copy + index + plan)
        # before executing.
        runtime, _p = self.make_runtime([
            tool_call("write_file", {"path": "out.txt",
                                     "content": "verified output\n"}),
            {"content": "Wrote out.txt."},
        ])
        project = os.path.join(self._tmp.name, "project")
        os.makedirs(os.path.join(project, "pkg"))
        with open(os.path.join(project, "pkg", "mod.py"), "w") as f:
            f.write("VALUE = 1\n")
        job_id = runtime.create_job(
            "write out.txt", project_path=project,
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "verified output"}],
            plan_with_provider=False, defer_prep=True)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertTrue(job["config"]["prep_pending"])
        self.assertEqual(self.store.list_tasks(job_id), [])
        self.assertFalse(os.path.exists(
            os.path.join(job["workspace"], "pkg", "mod.py")))
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        self.assertFalse(job["config"]["prep_pending"])
        self.assertTrue(os.path.exists(
            os.path.join(job["workspace"], "pkg", "mod.py")))
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("workspace_prepared", kinds)
        self.assertIn("planned", kinds)

    def test_deferred_prep_clarification_contract(self):
        # Ambiguous deferred submits still ask synchronously
        # (submit response shows the questions); answering
        # queues without prepping; the worker preps and plans
        # with the amended objective.
        runtime, _p = self.make_runtime([
            {"content": "Done."},
        ])
        job_id = runtime.create_job(
            "Clean up the code and make it better",
            plan_with_provider=False, clarify=True, defer_prep=True)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "waiting_clarification")
        self.assertTrue(job["config"]["prep_pending"])
        record = self.store.get_clarification(job_id)
        self.assertTrue(record["questions"])
        answers = {q["id"]: "Focus on pkg/mod.py; done means "
                            "file:out.txt exists"
                   for q in record["questions"]}
        result = runtime.answer_clarification(job_id, answers)
        self.assertTrue(result["ok"])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertTrue(job["config"]["prep_pending"])
        self.assertEqual(self.store.list_tasks(job_id), [])
        job = runtime.run_job(job_id)
        self.assertIn(job["status"],
                      ("reported", "verified_complete"))
        self.assertFalse(job["config"]["prep_pending"])
        messages = job["messages"] or []
        self.assertTrue(any(
            "Operator clarifications" in str(m.get("content") or "")
            for m in messages))

    def test_deferred_prep_failure_retries_on_resume(self):
        # A prep crash leaves prep_pending set and the job
        # interrupted; the next run retries prep instead of
        # executing unprepped.
        from unittest.mock import patch
        runtime, _p = self.make_runtime([{"content": "Done."}])
        job_id = runtime.create_job(
            "write out.txt in pkg/mod.py",
            criteria=[{"type": "file_exists", "path": "out.txt"}],
            plan_with_provider=False, defer_prep=True)
        with patch("hub.engineering.executor.prepare_workspace",
                   side_effect=OSError("copy failed")):
            job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "interrupted")
        self.assertTrue(job["config"]["prep_pending"])
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("workspace_prep_failed", kinds)
        job = runtime.run_job(job_id)
        self.assertFalse(job["config"]["prep_pending"])
        self.assertTrue(self.store.list_tasks(job_id))

    def test_claim_without_criteria_is_reported_not_verified(self):
        runtime, _p = self.make_runtime([{"content": "All done, trust me."}])
        job_id = runtime.create_job("do something")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        self.assertEqual(self.store.list_procedures(job_id), [])
        self.assertEqual(len(self.store.list_claims(job_id)), 1)

    def test_unmet_criteria_stays_reported(self):
        runtime, _p = self.make_runtime([{"content": "Done."}])
        job_id = runtime.create_job(
            "write missing.txt",
            criteria=[{"type": "file_exists", "path": "missing.txt"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")

    def test_verification_failure_feeds_back_and_recovers(self):
        # Cloud validation finding: a model whose work was 95%
        # done (report at the wrong path) ended unverified
        # because the failing criteria were never fed back.
        # Verification failure now returns the unmet criteria
        # to the model (bounded attempts) so it can fix them.
        runtime, _p = self.make_runtime([
            {"content": "All done."},
            tool_call("write_file",
                      {"path": "out.txt", "content": "done\n"}, "w1"),
            {"content": "Now done for real."},
        ])
        job_id = runtime.create_job(
            "write out.txt",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("verification_feedback", kinds)

    def test_pause_and_resume(self):
        runtime, _p = self.make_runtime([{"content": "finished"}])
        job_id = runtime.create_job("pause me")
        runtime.pause(job_id)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "paused")
        job = runtime.resume(job_id)
        self.assertEqual(job["status"], "reported")

    def test_cancel_queued_job(self):
        runtime, _p = self.make_runtime([{"content": "never"}])
        job_id = runtime.create_job("cancel me")
        job = runtime.cancel(job_id)
        self.assertEqual(job["status"], "cancelled")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "cancelled")

    def test_steering_applied_at_step_boundary(self):
        runtime, provider = self.make_runtime([
            tool_call("list_files", {}),
            {"content": "done"},
        ])
        job_id = runtime.create_job("steer me")
        runtime.steer(job_id, "prefer the deterministic path")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("steering_applied", kinds)

    def test_loop_detection_correction_then_pause(self):
        runtime, _p = self.make_runtime([
            tool_call("list_files", {}, cid="loop"),
        ])
        job_id = runtime.create_job("loop forever")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "paused")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("loop_correction", kinds)
        self.assertIn("loop_detected", kinds)

    def test_loop_detection_ignores_result_duration(self):
        # Identical run_python calls produce identical output
        # but different duration_s values; loop detection must
        # still trip (regression: duration in the result hash
        # hid a 12-call spin in the live benchmark).
        runtime, _p = self.make_runtime([
            tool_call("run_python",
                      {"code": "print('same')"}, cid="spin"),
        ])
        job_id = runtime.create_job("spin forever")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "paused")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("loop_correction", kinds)
        self.assertIn("loop_detected", kinds)

    def test_loop_detection_counts_individual_calls(self):
        # A model re-reading the same files in varying group
        # combinations produces a different group signature
        # every turn; per-call counting must still trip
        # (switch benchmark: 14 calls of rotating reads, no
        # correction).
        def pair(a, b):
            return {"content": None, "tool_calls": [
                {"id": "x1", "type": "function",
                 "function": {"name": "read_file",
                              "arguments": json.dumps(
                                  {"path": a})}},
                {"id": "x2", "type": "function",
                 "function": {"name": "read_file",
                              "arguments": json.dumps(
                                  {"path": b})}}]}
        runtime, _p = self.make_runtime([
            pair("a.txt", "b.txt"),
            pair("b.txt", "a.txt"),
            pair("a.txt", "b.txt"),
            pair("b.txt", "a.txt"),
            pair("a.txt", "b.txt"),
            pair("b.txt", "a.txt"),
        ])
        job_id = runtime.create_job("read forever")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "paused")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("loop_correction", kinds)
        self.assertIn("loop_detected", kinds)

    def test_result_hash_ignores_embedded_timings(self):
        # Test-runner output embeds elapsed time in text
        # ("Ran 13 tests in 0.042s"); identical failures with
        # different embedded timings are the same spin and must
        # hash identically, or loop detection never trips
        # (regression: reasoner benchmark looped edit+run_tests
        # five times without a correction).
        from hub.engineering.runtime import _result_hash
        a = {"ok": False,
             "output": "Ran 13 tests in 0.042s\nFAILED (failures=4)"}
        b = {"ok": False,
             "output": "Ran 13 tests in 0.317s\nFAILED (failures=4)"}
        c = {"ok": False,
             "output": "Ran 13 tests in 0.042s\nFAILED (failures=3)"}
        self.assertEqual(_result_hash(a), _result_hash(b))
        self.assertNotEqual(_result_hash(a), _result_hash(c))

    def test_permission_denial_recorded_and_fed_back(self):
        runtime, _p = self.make_runtime([
            tool_call("ssh_run", {"host_id": "h1", "argv": ["id"]}),
            {"content": "SSH is unavailable; stopping."},
        ])
        job_id = runtime.create_job("try ssh")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        metrics = self.store.metrics(job_id)
        self.assertGreaterEqual(metrics["unauthorized_action_denials"], 1)
        # The denial never reached a journal execution.
        journal = self.store.journal_list(job_id)
        self.assertFalse(any(r["tool"] == "ssh_run" for r in journal))

    def test_approval_flow_pauses_then_runs(self):
        profile = policy.CapabilityProfile(allow_network=True)
        runtime, _p = self.make_runtime([
            tool_call("fetch_url", {"url": "https://example.invalid/page"}),
            {"content": "fetched (or failed); done"},
        ], profile=profile)
        job_id = runtime.create_job("fetch a page")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "waiting_approval")
        approvals = [e for e in self.store.list_events(job_id)
                     if e["kind"] == "approval_required"]
        self.assertTrue(approvals)
        approval_id = approvals[0]["data"]["approval_id"]
        runtime.approve(approval_id, approved=True)
        # Mock the network at the tool boundary for the resumed run.
        from hub.engineering.tools import browser as browser_tools
        original = browser_tools._open_url

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=-1):
                return b"<html><body>hello</body></html>"

            def geturl(self):
                return "https://example.invalid/page"

            @property
            def headers(self):
                class H:
                    def get_content_type(self):
                        return "text/html"
                return H()
        browser_tools._open_url = lambda url, timeout=30: FakeResponse()
        try:
            job = runtime.resume(job_id)
        finally:
            browser_tools._open_url = original
        self.assertEqual(job["status"], "reported")
        journal = self.store.journal_list(job_id)
        fetch_rows = [r for r in journal if r["tool"] == "fetch_url"]
        self.assertTrue(fetch_rows)
        self.assertEqual(fetch_rows[0]["status"], "finished")

    def test_subagent_bounds(self):
        runtime, _p = self.make_runtime([{"content": "child done"}])
        parent_id = runtime.create_job("parent")
        result = runtime.delegate(
            parent_id, "child goal", max_calls=10_000,
            requested_profile=policy.CapabilityProfile(allow_disk=True,
                                                       max_depth=9))
        self.assertTrue(result["ok"])
        parent_budgets = self.store.get_job(parent_id)["config"]["budgets"]
        self.assertLessEqual(result["max_calls"],
                             parent_budgets["max_calls"])
        self.assertFalse(result["profile"]["allow_disk"])
        child = self.store.get_job(result["child_job_id"])
        self.assertEqual(child["parent_job_id"], parent_id)
        self.assertEqual(child["depth"], 1)
        # Depth bound: a depth-2 job cannot delegate further.
        deep = runtime.delegate(result["child_job_id"], "grandchild",
                                run_child=False)
        self.assertTrue(deep["ok"])
        too_deep = runtime.delegate(deep["child_job_id"], "great-grandchild",
                                    run_child=False)
        self.assertFalse(too_deep["ok"])

    def test_crash_recovery_unknown_tool_not_replayed(self):
        # Simulate a crash: a non-idempotent tool journaled as
        # started, job left running with an expired lease.
        runtime, provider = self.make_runtime([{"content": "reconciled"}])
        job_id = runtime.create_job("crash recovery")
        # The graph starts with deterministic prerequisite steps;
        # the crash simulation targets the model task.
        task = [t for t in self.store.list_tasks(job_id)
                if not t.get("kind")][0]
        self.store.set_status(job_id, "running")
        self.store.acquire_lease(job_id, "dead-worker", ttl_s=-1)
        # The runtime keys idempotency by job:task:step:tool:argshash.
        import hashlib
        args = {"path": "a.txt", "old_text": "x", "new_text": "y"}
        args_hash = hashlib.sha256(json.dumps(
            args, sort_keys=True, default=str).encode()).hexdigest()
        key = "%s:%s:%d:%s:%s" % (job_id, task["id"], 1, "edit_file",
                                  args_hash[:16])
        self.store.journal_start(job_id, "edit_file", args, key,
                                 idempotent=False, task_id=task["id"])
        report = self.store.recover()
        self.assertIn(job_id, report["interrupted_jobs"])
        runtime2, provider2 = self.make_runtime([
            tool_call("edit_file", args),
            {"content": "reconciled without replay"},
        ])
        runtime2.store = self.store
        job = runtime2.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        journal = self.store.journal_get(key)
        self.assertEqual(journal["status"], "unknown")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("tool_unknown_not_replayed", kinds)

    def _fixture_capability(self, name, binary_rel, script):
        """Patch a capability to a hermetic fixture download.

        Builds a tiny zip holding a fake tool script, pins its
        sha256/size in the registry (restored on cleanup), and
        returns a fetcher that serves the fixture bytes. No
        network is touched.
        """
        import hashlib
        import io
        import zipfile
        from hub.engineering import capabilities
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo(binary_rel)
            info.external_attr = 0o755 << 16
            zf.writestr(info, script)
        payload = buf.getvalue()
        cap = capabilities.REGISTRY[name]
        original = cap.install
        key = capabilities._host_key()
        cap.install = {"kind": "download", "version": "fixture",
                       "platforms": {key: {
                           "url": "https://fixtures.invalid/%s.zip" % name,
                           "sha256": hashlib.sha256(payload).hexdigest(),
                           "size": len(payload), "archive": "zip",
                           "binary_rel": binary_rel,
                           "version": "fixture"}}}

        def restore():
            cap.install = original
        self.addCleanup(restore)

        def fetcher(url, dest, timeout=0):
            with open(dest, "wb") as f:
                f.write(payload)
            return len(payload), url
        return fetcher

    def test_provider_plan_task_graph_order(self):
        # Hermetic capability fixtures: fake adb + mkimage served
        # by the injected fetcher (pinned sha256 still enforced).
        adb_fetch = self._fixture_capability(
            "adb", "platform-tools/adb",
            "#!/bin/sh\n"
            "if [ \"$1\" = \"version\" ]; then\n"
            "  echo \"Android Debug Bridge version 1.0.41\"\n"
            "  echo \"Version 37.0.4-17106620\"\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = \"devices\" ]; then\n"
            "  echo \"List of devices attached\"\n"
            "  echo \"\"\n"
            "  exit 0\n"
            "fi\n"
            "exit 0\n")
        mk_fetch = self._fixture_capability(
            "mkimage", "mkimage",
            "#!/bin/sh\necho \"mkimage version 2024.01\"\n")

        def fetcher(url, dest, timeout=0):
            if "mkimage" in url:
                return mk_fetch(url, dest)
            return adb_fetch(url, dest)

        writes = {
            "Identify tablet board and drivers":
                ("artifacts/board-identification.md",
                 "Board: unverified without hardware.\n"),
            "Research Linux-sunxi and U-Boot compatibility":
                ("artifacts/sunxi-research.md",
                 "sunxi/U-Boot research notes.\n"),
            "Build kernel and root filesystem":
                ("artifacts/kernel-build.md",
                 "Kernel build blocked on hardware ID.\n"),
            "Produce Alpine microSD image plan":
                ("artifacts/alpine-image.md",
                 "Alpine image plan; media write needs approval.\n"),
            "prepare image notes":
                ("notes.txt", "bootable image plan\n"),
        }

        def provider(request):
            if "tools" not in request:
                plan = {"tasks": [
                    {"id": "task-1", "title": "detect tablet",
                     "depends_on": [],
                     "acceptance_criteria": [
                         {"type": "file_contains", "path": "detect.txt",
                          "text": "Hipstreet"}]},
                    {"id": "task-2", "title": "prepare image notes",
                     "depends_on": ["task-1"],
                     "acceptance_criteria": [
                         {"type": "file_contains", "path": "notes.txt",
                          "text": "bootable"}]}]}
                return {"message": {"content": json.dumps(plan)},
                        "usage": {"total_tokens": 5},
                        "provider": "mock", "model": "mock-1"}
            text = json.dumps(request.get("messages"))
            state = provider.state
            for title, (path, content) in writes.items():
                if ("task=%s" % title) in text and not state.get(title):
                    state[title] = True
                    return {"message": tool_call(
                        "write_file", {"path": path, "content": content}),
                        "usage": {"total_tokens": 5}, "provider": "mock",
                        "model": "mock-1"}
            return {"message": {"content": "task complete"},
                    "usage": {"total_tokens": 5}, "provider": "mock",
                    "model": "mock-1"}
        provider.state = {}
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider,
                          capability_fetcher=fetcher)
        job_id = runtime.create_job(
            "detect my Hipstreet tablet and prepare a bootable image")
        tasks = self.store.list_tasks(job_id)
        # The deterministic prerequisite pass guarantees the full
        # setup chain ahead of the model work; the model's own
        # "detect tablet" restates a guaranteed step and is deduped.
        kinds = [(t.get("kind") or "model", t.get("capability") or "")
                 for t in tasks]
        self.assertEqual(kinds[0], ("detect_host", ""))
        self.assertIn(("ensure_capability", "adb"), kinds)
        self.assertIn(("ensure_capability", "mkimage"), kinds)
        self.assertIn(("detect_tablet", ""), kinds)
        self.assertIn(("adb_audit", ""), kinds)
        titles = [t["title"] for t in tasks]
        self.assertNotIn("detect tablet", titles)
        # The graph is one dependency chain ending at the model
        # task and rooted at host detection.
        by_id = {t["id"]: t for t in tasks}
        tail = [t for t in tasks if t["title"] == "prepare image notes"][0]
        chain = []
        node = tail
        while node is not None:
            chain.append(node["title"])
            deps = node["depends_on"]
            node = by_id[deps[0]] if deps else None
        self.assertEqual(len(chain), len(tasks))
        self.assertEqual(chain[-1], "Detect host environment")
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        workspace = job["workspace"]
        for rel in ("artifacts/host-report.json",
                    "artifacts/tablet-detection.json",
                    "artifacts/adb-audit.md",
                    "artifacts/board-identification.md",
                    "artifacts/alpine-image.md", "notes.txt"):
            self.assertTrue(os.path.isfile(os.path.join(workspace, rel)),
                            rel)
        installs = {r["capability"]: r for r in
                    self.store.list_capability_installs(job_id)}
        self.assertEqual(installs["adb"]["status"], "installed")
        self.assertEqual(installs["adb"]["scope"], "workspace")
        self.assertTrue(installs["adb"]["sha256"])
        self.assertEqual(installs["mkimage"]["status"], "installed")
        detection = json.loads(open(os.path.join(
            workspace, "artifacts/tablet-detection.json")).read())
        self.assertTrue(detection["adb_present"])
        self.assertEqual(detection["devices"], [])

    def test_budget_exhausted(self):
        runtime, _p = self.make_runtime([
            tool_call("list_files", {}, cid="a"),
            tool_call("list_files", {}, cid="b"),
        ])
        job_id = runtime.create_job("budget", budgets={"max_calls": 1})
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "budget_exhausted")


class RouterAndContextTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def _transport(self, profile, payload):
        return {"choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10,
                          "total_tokens": 30}}

    def test_local_first_and_escalation_reason(self):
        local = ProviderProfile("local", "http://127.0.0.1:8080/v1", "local",
                                kind="local_llama", external=False,
                                allow_private_data=True, priority=0)
        external = ProviderProfile("openrouter", "https://openrouter.ai/api/v1",
                                   "m", key_env="", external=True, priority=10,
                                   price_prompt_per_1k=0.001,
                                   price_completion_per_1k=0.002)
        router = Router([local, external], transport=self._transport,
                        store=self.store)
        result = router.complete({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(result["provider"], "local")
        self.assertIn("local-first", result["routing_reason"])
        result = router.complete({"messages": [{"role": "user", "content": "hi"}],
                                  "failures": 3, "allow_escalation": True,
                                  "disclosure_policy": "external_ok"})
        self.assertEqual(result["provider"], "openrouter")
        self.assertIn("escalated", result["routing_reason"])
        self.assertIsNotNone(result["cost"])

    def test_privacy_gate_blocks_external_private_data(self):
        external = ProviderProfile("openrouter", "https://openrouter.ai/api/v1",
                                   "m", external=True,
                                   allow_private_data=False, priority=0)
        router = Router([external], transport=self._transport,
                        store=self.store)
        job_id = self.store.create_job("privacy")
        with self.assertRaises(PrivacyBlocked):
            router.complete({
                "messages": [{"role": "tool", "tool_call_id": "1",
                              "content": "private file contents"}],
                "job_id": job_id, "disclosure_policy": "local_only"})
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("privacy_blocked", kinds)

    def test_unknown_usage_and_cost_stay_none(self):
        def transport(profile, payload):
            return {"choices": [{"message": {"content": "ok"}}]}
        local = ProviderProfile("local", "http://127.0.0.1:8080/v1", "local",
                                external=False, priority=0)
        router = Router([local], transport=transport)
        result = router.complete({"messages": []})
        self.assertIsNone(result["usage"]["total_tokens"])
        self.assertIsNone(result["cost"])

    def test_retrieval_returns_targeted_excerpts_not_repo(self):
        job_id = self.store.create_job("retrieval")
        workspace = os.path.join(self._tmp.name, "ws")
        os.makedirs(workspace)
        total = 0
        for i in range(30):
            body = "\n".join("filler line %d %d" % (i, n) for n in range(200))
            if i == 7:
                body += "\ndef hipstreet_tablet_probe():\n    return 'tablet'\n"
            with open(os.path.join(workspace, "mod_%02d.py" % i), "w") as f:
                f.write(body)
            total += len(body)
        context.build_code_index(self.store, job_id, workspace)
        retrieval = context.targeted_retrieval(
            self.store, job_id, workspace, "hipstreet tablet probe")
        self.assertTrue(retrieval["excerpts"])
        self.assertLess(retrieval["retrieved_bytes"], total // 4)
        for excerpt in retrieval["excerpts"]:
            self.assertLessEqual(
                excerpt["end_line"] - excerpt["start_line"], 24)
            self.assertTrue(excerpt["sha256"])
        self.assertTrue(any("hipstreet" in e["text"]
                            for e in retrieval["excerpts"]))

    def test_compaction_preserves_tool_groups_and_policy(self):
        messages = [{"role": "system", "content": "TRUSTED POLICY"}]
        for i in range(12):
            messages.append({"role": "user", "content": "question %d %s" % (i, "x" * 400)})
            messages.append({"role": "assistant", "content": None,
                             "tool_calls": [{"id": "c%d" % i, "type": "function",
                                             "function": {"name": "read_file",
                                                          "arguments": "{}"}}]})
            messages.append({"role": "tool", "tool_call_id": "c%d" % i,
                             "content": "result %d sha256=%s" % (i, "a" * 64)})
        compacted, info = context.compact_messages(messages,
                                                   max_tokens_est=800)
        self.assertEqual(info["compaction_count"], 1)
        self.assertEqual(compacted[0]["content"], "TRUSTED POLICY")
        # No orphan tool messages, no assistant tool_calls without
        # their results in the retained tail.
        pending = set()
        for msg in compacted:
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                pending |= {tc["id"] for tc in msg["tool_calls"]}
            if msg.get("role") == "tool":
                self.assertIn(msg["tool_call_id"], pending)
                pending.discard(msg["tool_call_id"])
        self.assertLess(info["after_tokens"], info["before_tokens"])

    def test_legacy_provider_adapter(self):
        job_id = self.store.create_job("legacy")
        runtime = Runtime(self.store, provider=lambda job: (
            {"content": "legacy reply"}, {"total_tokens": 7}))
        result = runtime._call_provider({"messages": []}, job_id,
                                        policy.CapabilityProfile(),
                                        "local_only")
        self.assertEqual(result["message"]["content"], "legacy reply")
        self.assertEqual(result["usage"]["total_tokens"], 7)


if __name__ == "__main__":
    unittest.main()
