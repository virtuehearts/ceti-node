"""Conversational layer: job chat grounding, the steering
confirmation gate, mid-step interrupt integrity, clarification
flow, and the bridge queue/chat/interrupt surface.

Scripted providers only — no network, no spend. Chat answers are
asserted against the job's real recorded evidence (citations must
resolve to store records), never against model prose alone.
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.console_bridge import ConsoleBridge, Profile  # noqa: E402
from hub.engineering import conversation, policy, receipts  # noqa: E402
from hub.engineering.runtime import Runtime  # noqa: E402
from hub.engineering.store import Store  # noqa: E402


def tool_call(name, args, cid="c1"):
    return {"content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def _result(message):
    return {"message": message,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15},
            "provider": "mock", "model": "mock-1",
            "routing_reason": "test provider"}


def convo_provider(task_responses=(), chat_fn=None, clarify_fn=None):
    """Provider dispatching on request kind.

    kind=chat / kind=clarify go to the chat/clarify hooks; calls
    without tools are planning calls (non-JSON → fallback plan);
    calls with tools walk task_responses (callables allowed).
    """
    state = {"i": 0, "requests": [], "chat_requests": [],
             "clarify_requests": []}

    def provider(request):
        kind = request.get("kind") or ""
        if kind == "chat":
            state["chat_requests"].append(request)
            if chat_fn is not None:
                return chat_fn(request, state)
            return _result({"content":
                            "The job state doesn't answer that."})
        if kind == "clarify":
            state["clarify_requests"].append(request)
            if clarify_fn is not None:
                return clarify_fn(request, state)
            return _result({"content": json.dumps({"questions": [
                "Which files or area should this focus on?",
                "What does done look like?"]})})
        state["requests"].append(request)
        if "tools" not in request:
            return _result({"content": "no plan"})
        i = state["i"]
        state["i"] += 1
        message = task_responses[min(i, len(task_responses) - 1)] \
            if task_responses else {"content": "done"}
        if callable(message):
            message = message(request, state)
        return _result(message)
    provider.state = state
    return provider


def evidence_tags(request):
    """Map evidence tag -> (kind, ref) from a chat request."""
    text = ""
    for message in request.get("messages") or []:
        if message.get("role") == "user":
            text = message.get("content") or ""
    return {m.group(1): (m.group(2), m.group(3))
            for m in re.finditer(r"\[(E\d+)\] \((\w+) ([^)]*)\)", text)}


class ConversationRuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "autonomy")
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def make_runtime(self, provider, profile=None):
        return Runtime(self.store, data_dir=self.data_dir,
                       provider=provider, profile=profile)

    def failed_job(self, provider):
        """A job whose claim failed verification (real failure state)."""
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "write out.txt containing the word done",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        self.assertTrue(self.store.list_verifications(job_id))
        return runtime, job_id

    # ---- chat grounding -------------------------------------------

    def test_chat_cites_real_job_evidence(self):
        def chat_fn(request, state):
            tags = evidence_tags(request)
            cite = None
            for tag, (kind, _ref) in tags.items():
                if kind == "verification":
                    cite = tag
                    break
            if cite is None:
                cite = sorted(tags)[0]
            return _result({"content":
                            "The verification failed: out.txt was "
                            "never written [%s]." % cite})
        provider = convo_provider([{"content": "All done."}],
                                  chat_fn=chat_fn)
        runtime, job_id = self.failed_job(provider)
        calls_before = self.store.get_job(job_id)["calls"]
        out = runtime.chat(job_id, "What failed?")
        self.assertTrue(out["ok"])
        self.assertFalse(out["fallback"])
        self.assertTrue(out["citations"])
        # Every citation resolves to a real store record.
        task_ids = {t["id"] for t in self.store.list_tasks(job_id)}
        seqs = {e["seq"] for e in self.store.list_events(job_id)}
        for citation in out["citations"]:
            kind, ref = citation["kind"], citation["ref"]
            if kind == "task":
                self.assertIn(ref, task_ids)
            elif kind == "event":
                self.assertIn(int(ref), seqs)
            elif kind == "verification":
                self.assertIn(ref.split(":")[0], task_ids)
            elif kind == "job":
                self.assertEqual(ref, job_id)
        # Q&A counts against the job budget.
        job = self.store.get_job(job_id)
        self.assertEqual(job["calls"], calls_before + 1)
        self.assertGreater(job["usage"].get("total_tokens", 0), 0)

    def test_chat_invented_citations_dropped(self):
        provider = convo_provider(
            [{"content": "All done."}],
            chat_fn=lambda req, st: _result(
                {"content": "Everything is fine [E999]."}))
        runtime, job_id = self.failed_job(provider)
        out = runtime.chat(job_id, "What failed?")
        self.assertEqual(out["citations"], [])
        self.assertEqual(out["invalid_citations"], 1)
        # A real answer with dropped invented citations is not
        # the refusal: the console keeps its warning for it.
        self.assertFalse(out["refusal"])

    def test_chat_refusal_flagged_for_clean_render(self):
        # The instructed refusal is an intentional answer; the
        # flag lets the console render it without the
        # "No citations" warning. It must survive into history.
        provider = convo_provider(
            [{"content": "All done."}],
            chat_fn=lambda req, st: _result(
                {"content": "The job state doesn't answer that. "
                            "No test output is recorded."}))
        runtime, job_id = self.failed_job(provider)
        out = runtime.chat(job_id, "What is the capital of France?")
        self.assertTrue(out["refusal"])
        self.assertEqual(out["citations"], [])
        self.assertEqual(out["invalid_citations"], 0)
        history = runtime.chat_history(job_id)
        answers = [e for e in history["entries"]
                   if e["kind"] == "chat_answer"]
        self.assertTrue(answers[-1]["data"]["refusal"])
        self.assertEqual(
            answers[-1]["data"]["invalid_citations"], 0)
        self.assertTrue(conversation.is_refusal(out["answer"]))
        self.assertFalse(conversation.is_refusal(
            "Everything is fine [E999]."))

    def test_chat_provider_failure_falls_back_labelled(self):
        def boom(request, state):
            raise RuntimeError("provider down")
        provider = convo_provider([{"content": "All done."}],
                                  chat_fn=boom)
        runtime, job_id = self.failed_job(provider)
        out = runtime.chat(job_id, "What is left?")
        self.assertTrue(out["fallback"])
        self.assertIn("deterministic summary", out["answer"])
        self.assertIn("reported", out["answer"])

    def test_chat_budget_exhausted_uses_recorded_state(self):
        provider = convo_provider(
            [{"content": "done"}],
            chat_fn=lambda req, st: _result(
                {"content": "The job state doesn't answer that."}))
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "write out.txt containing the word done",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}],
            budgets={"max_calls": 1})
        first = runtime.chat(job_id, "What is the goal?")
        self.assertFalse(first["fallback"])
        second = runtime.chat(job_id, "And now?")
        self.assertTrue(second["fallback"])
        self.assertEqual(second["budget_exhausted"], "calls")
        # The exhausted chat never reached the provider.
        self.assertEqual(len(provider.state["chat_requests"]), 1)

    # ---- steering gate ---------------------------------------------

    def test_steering_proposal_gate(self):
        provider = convo_provider([
            tool_call("list_files", {}),
            {"content": "done"},
        ])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("audit the workspace files")
        out = runtime.chat(
            job_id,
            "Stop using that library, use the standard library "
            "instead")
        self.assertIsNotNone(out["proposal"])
        # Unconfirmed: nothing is queued, the job is unchanged.
        self.assertEqual(self.store.pop_steering(job_id), [])
        self.assertEqual(len(runtime.chat_history(job_id)
                             ["pending_proposals"]), 1)
        confirmed = runtime.confirm_steer(
            job_id, out["proposal"]["proposal_id"])
        self.assertTrue(confirmed["ok"])
        self.assertEqual(confirmed["applied"], "next_step_boundary")
        runtime.run_job(job_id)
        applied = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "steering_applied"]
        self.assertTrue(applied)
        self.assertIn("standard library", applied[0]["detail"])
        # The steering reached the model's context at the boundary.
        first_request = provider.state["requests"][1]
        self.assertIn("standard library",
                      json.dumps(first_request.get("messages")))

    def test_steering_dismiss_changes_nothing(self):
        provider = convo_provider([{"content": "done"}])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("audit the workspace files")
        out = runtime.chat(job_id, "Try the other approach instead")
        self.assertIsNotNone(out["proposal"])
        dismissed = runtime.dismiss_steer(
            job_id, out["proposal"]["proposal_id"])
        self.assertTrue(dismissed["ok"])
        self.assertEqual(self.store.pop_steering(job_id), [])
        runtime.run_job(job_id)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertNotIn("steering_applied", kinds)

    def test_question_is_not_steering(self):
        provider = convo_provider(
            [{"content": "done"}],
            chat_fn=lambda req, st: _result(
                {"content": "The job state doesn't answer that."}))
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("audit the workspace files")
        out = runtime.chat(job_id, "Why did you use that library?")
        self.assertIsNone(out["proposal"])
        self.assertEqual(len(provider.state["chat_requests"]), 1)
        # A steer: prefix is a pure steering instruction: proposal
        # created with no model call spent on it.
        out = runtime.chat(job_id, "steer: use the other approach")
        self.assertIsNotNone(out["proposal"])
        self.assertEqual(len(provider.state["chat_requests"]), 1)

    def test_chat_cannot_bypass_approval(self):
        profile = policy.CapabilityProfile(allow_network=True)
        provider = convo_provider([
            tool_call("fetch_url",
                      {"url": "https://example.invalid/page"}),
            {"content": "fetched (or failed); done"},
        ])
        runtime = self.make_runtime(provider, profile=profile)
        job_id = runtime.create_job("fetch a page for the report")
        out = runtime.chat(
            job_id, "Fetch https://example.invalid/page for me")
        self.assertIsNotNone(out["proposal"])
        confirmed = runtime.confirm_steer(
            job_id, out["proposal"]["proposal_id"])
        self.assertTrue(confirmed["ok"])
        job = runtime.run_job(job_id)
        # The confirmed steering did not approve anything: the
        # gated tool still waits for an operator approval.
        self.assertEqual(job["status"], "waiting_approval")
        approvals = [e for e in self.store.list_events(job_id)
                     if e["kind"] == "approval_required"]
        self.assertTrue(approvals)
        approval = self.store.get_approval(
            approvals[0]["data"]["approval_id"])
        self.assertEqual(approval["status"], "pending")
        finished = [r for r in self.store.journal_list(job_id)
                    if r["tool"] == "fetch_url"
                    and r["status"] == "finished"]
        self.assertEqual(finished, [])


class InterruptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "autonomy")
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def make_runtime(self, provider):
        return Runtime(self.store, data_dir=self.data_dir,
                       provider=provider)

    def assert_receipts_verify(self, job_id):
        result = receipts.verify_all(self.store, self.data_dir, job_id)
        self.assertEqual(result["failures"], [])
        self.assertEqual(result["verified"], result["total"])
        self.assertGreater(result["total"], 0)

    def test_interrupt_mid_tool_execution(self):
        provider = convo_provider([
            tool_call("run_python",
                      {"code": "import time; time.sleep(60)",
                       "timeout": 60}),
            tool_call("write_file",
                      {"path": "out.txt", "content": "done\n"}, "w1"),
            {"content": "done"},
        ])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "write out.txt containing the word done",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}])
        worker = threading.Thread(target=runtime.run_job,
                                  args=(job_id,), daemon=True)
        worker.start()
        deadline = time.time() + 90
        started = []
        while time.time() < deadline:
            started = [r for r in self.store.journal_list(job_id)
                       if r["status"] == "started"]
            if started:
                break
            time.sleep(0.2)
        self.assertTrue(started, "tool never started")
        out = runtime.interrupt(
            job_id, redirect="write the file directly instead of "
                             "sleeping")
        self.assertTrue(out["ok"])
        worker.join(timeout=90)
        self.assertFalse(worker.is_alive())
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "paused")
        rows = [r for r in self.store.journal_list(job_id)
                if r["tool"] == "run_python"]
        self.assertEqual(rows[0]["status"], "interrupted")
        # The interrupted step burned no retry; the reserved call
        # stands (the provider did the work).
        self.assertEqual(job["calls"], 1)
        self.assertEqual(job["retries"], 0)
        self.assert_receipts_verify(job_id)
        interrupt_receipts = [
            r for r in self.store.list_receipts(job_id)
            if json.loads(r.get("payload_json") or "{}").get("tool")
            == "operator_interrupt"]
        self.assertEqual(len(interrupt_receipts), 1)
        # Resume: the model sees the unknown-outcome tool result
        # and the redirect steering; the job completes verified.
        job = runtime.resume(job_id)
        self.assertEqual(job["status"], "verified_complete")
        applied = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "steering_applied"]
        self.assertTrue(any("directly instead of sleeping"
                            in e["detail"] for e in applied))
        resumed_request = provider.state["requests"][2]
        context = json.dumps(resumed_request.get("messages"))
        self.assertIn("interrupted by operator", context)
        self.assertIn("not replayed", context)
        self.assert_receipts_verify(job_id)

    def test_interrupt_mid_provider_call(self):
        holder = {}

        def interrupt_then_call(request, state):
            holder["runtime"].interrupt(holder["job_id"])
            return tool_call("write_file",
                             {"path": "should_not_exist.txt",
                              "content": "x"})

        provider = convo_provider([
            interrupt_then_call,
            tool_call("write_file",
                      {"path": "out.txt", "content": "done\n"}, "w1"),
            {"content": "done"},
        ])
        runtime = self.make_runtime(provider)
        holder["runtime"] = runtime
        job_id = runtime.create_job(
            "write out.txt containing the word done",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}])
        holder["job_id"] = job_id
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "paused")
        workspace = self.store.get_job(job_id)["workspace"]
        self.assertFalse(os.path.exists(
            os.path.join(workspace, "should_not_exist.txt")))
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("turn_interrupted", kinds)
        # The discarded turn executed no tool and burned no retry.
        self.assertEqual(self.store.journal_list(job_id), [])
        job = self.store.get_job(job_id)
        self.assertEqual(job["calls"], 1)
        self.assertEqual(job["retries"], 0)
        job = runtime.resume(job_id)
        self.assertEqual(job["status"], "verified_complete")
        self.assert_receipts_verify(job_id)

    def test_interrupt_queued_job_queues_redirect(self):
        provider = convo_provider([
            tool_call("list_files", {}),
            {"content": "done"},
        ])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("audit the workspace files")
        out = runtime.interrupt(job_id, redirect="prefer the stdlib")
        self.assertTrue(out["ok"])
        # Interrupt is an explicit stop: the queued job pauses
        # (queue dispatch must not relaunch it) and the redirect
        # applies on resume.
        self.assertEqual(self.store.get_job(job_id)["status"], "paused")
        runtime.resume(job_id)
        applied = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "steering_applied"]
        self.assertTrue(any("prefer the stdlib" in e["detail"]
                            for e in applied))
        self.assert_receipts_verify(job_id)


class ClarificationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "autonomy")
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def make_runtime(self, provider):
        return Runtime(self.store, data_dir=self.data_dir,
                       provider=provider)

    def test_ambiguous_goal_asks_then_answers_fold_into_plan(self):
        provider = convo_provider([
            tool_call("write_file",
                      {"path": "artifacts/report.md",
                       "content": "# report\n"}, "w1"),
            {"content": "report written"},
        ])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("improve the code", clarify=True)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "waiting_clarification")
        record = self.store.get_clarification(job_id)
        self.assertEqual(record["status"], "asked")
        self.assertLessEqual(len(record["questions"]), 3)
        self.assertEqual(record["source"], "provider")
        # An unplanned job never runs.
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "waiting_clarification")
        out = runtime.answer_clarification(job_id, {
            "q1": "focus on hub/engineering/runtime.py",
            "q2": "done means file:artifacts/report.md exists"})
        self.assertTrue(out["ok"])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertIn({"type": "file_exists",
                       "path": "artifacts/report.md"},
                      job["criteria"])
        messages = json.dumps(job["messages"])
        self.assertIn("Operator clarifications", messages)
        self.assertIn("hub/engineering/runtime.py", messages)
        self.assertTrue(self.store.list_tasks(job_id))
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")

    def test_clarification_skip_proceeds(self):
        provider = convo_provider([{"content": "done"}])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("improve the code", clarify=True)
        self.assertEqual(self.store.get_job(job_id)["status"],
                         "waiting_clarification")
        out = runtime.skip_clarification(job_id)
        self.assertTrue(out["ok"])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertNotIn("Operator clarifications",
                         json.dumps(job["messages"]))
        self.assertTrue(self.store.list_tasks(job_id))

    def test_precise_goal_skips_clarification(self):
        provider = convo_provider([{"content": "done"}])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "write out.txt containing the word done",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}],
            clarify=True)
        self.assertEqual(self.store.get_job(job_id)["status"], "queued")
        self.assertEqual(provider.state["clarify_requests"], [])

    def test_clarification_template_fallback(self):
        def boom(request, state):
            raise RuntimeError("provider down")
        provider = convo_provider([{"content": "done"}],
                                  clarify_fn=boom)
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("improve the code", clarify=True)
        self.assertEqual(self.store.get_job(job_id)["status"],
                         "waiting_clarification")
        record = self.store.get_clarification(job_id)
        self.assertEqual(record["source"], "template")
        self.assertTrue(1 <= len(record["questions"]) <= 3)

    def test_clarify_disabled_never_holds(self):
        provider = convo_provider([{"content": "done"}])
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("improve the code", clarify=False)
        self.assertEqual(self.store.get_job(job_id)["status"], "queued")


_REAL_POPEN = __import__("subprocess").Popen


class FakeProc:
    def __init__(self, pid=424242):
        self.pid = pid
        self._rc = None
        self.terminate_calls = 0

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminate_calls += 1
        if self._rc is None:
            self._rc = -15

    def kill(self):
        if self._rc is None:
            self._rc = -9

    def wait(self, timeout=None):
        return self._rc


def fake_popen_factory(procs):
    """Popen side_effect: fake only worker launches; sandbox
    probes (also Popen) delegate to the real Popen captured at
    import time."""
    def factory(*args, **kwargs):
        argv = list(args[0]) if args else []
        if len(argv) >= 2 and argv[-2] in ("worker", "resume"):
            proc = FakeProc(pid=424242 + len(procs))
            procs.append(proc)
            return proc
        return _REAL_POPEN(*args, **kwargs)
    return factory


class BridgeConversationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "jobs")
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")
        self.provider = convo_provider(
            [{"content": "done"}],
            chat_fn=self._chat_fn)
        self.runtime = Runtime(self.store, data_dir=self.data_dir,
                               provider=self.provider)
        self.bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock")},
            self._tmp.name, store=self.store, runtime=self.runtime)

    @staticmethod
    def _chat_fn(request, state):
        tags = evidence_tags(request)
        tag = sorted(tags)[0] if tags else "E1"
        return _result({"content":
                        "Per the recorded job state [%s]." % tag})

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_clarification_hold_then_answer_launches(self, popen,
                                                      _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        job = self.bridge.start("improve the code", "local")
        self.assertEqual(job["status"], "waiting_clarification")
        self.assertFalse(job["worker_active"])
        self.assertEqual(len(procs), 0)
        self.assertTrue(job["clarification"]["questions"])
        out = self.bridge.answer_clarification(
            job["id"], {"q1": "focus on hub/engineering/runtime.py"})
        self.assertEqual(len(procs), 1)
        self.assertTrue(out["worker_active"])
        self.assertEqual(out["clarification"]["status"], "answered")

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_chat_round_trip(self, popen, _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        job = self.bridge.start(
            "write out.txt containing the word done", "local",
            acceptance_criteria=["file:out.txt"], clarify=False)
        out = self.bridge.chat(job["id"], "What is this job doing?")
        self.assertTrue(out["ok"])
        self.assertTrue(out["citations"])
        history = self.bridge.chat_history(job["id"])
        kinds = [e["kind"] for e in history["entries"]]
        self.assertIn("chat_question", kinds)
        self.assertIn("chat_answer", kinds)
        answer = [e for e in history["entries"]
                  if e["kind"] == "chat_answer"][0]
        self.assertTrue(answer["data"]["citations"])

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_interrupt_terminates_worker_and_settles(self, popen,
                                                     _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        job = self.bridge.start("audit the workspace files", "local",
                                clarify=False)
        self.assertTrue(job["worker_active"])
        out = self.bridge.interrupt(
            job["id"], redirect="try the other approach")
        self.assertGreaterEqual(procs[0].terminate_calls, 1)
        self.assertEqual(out["status"], "paused")
        self.assertIsNotNone(out["interrupt"]["settled_at"])
        self.assertEqual(self.store.pop_steering(job["id"]),
                         ["try the other approach"])

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_confirm_steer_with_interrupt(self, popen, _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        job = self.bridge.start("audit the workspace files", "local",
                                clarify=False)
        self.bridge.chat(job["id"], "Try the other approach instead")
        status = self.bridge.status(job["id"])
        self.assertEqual(len(status["pending_proposals"]), 1)
        proposal_id = status["pending_proposals"][0]["proposal_id"]
        out = self.bridge.confirm_steer(job["id"], proposal_id,
                                        interrupt=True)
        self.assertEqual(out["steer_applied"], "interrupt")
        self.assertGreaterEqual(procs[0].terminate_calls, 1)
        self.assertEqual(out["status"], "paused")
        self.assertEqual(out["pending_proposals"], [])
        self.assertEqual(self.store.pop_steering(job["id"]),
                         ["Try the other approach instead"])


if __name__ == "__main__":
    unittest.main()
