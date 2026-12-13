"""Phase A.1 routing: roles, escalation, content tool-call parsing,
streaming TTFT, mid-mission switching, operator switch, and the
advisory-only model review. Fake transports only — no live models.
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import policy
from hub.engineering import router as router_mod
from hub.engineering.router import (
    PrivacyBlocked, ProviderError, ProviderProfile, Router,
    escalation_triggered, parse_content_tool_calls)
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store

TOOLS = [{"type": "function", "function": {"name": "read_file"}},
         {"type": "function", "function": {"name": "write_file"}},
         {"type": "function", "function": {"name": "list_files"}}]
TOOL_NAMES = ["read_file", "write_file", "list_files"]


def ok_transport(content="ok", usage=None):
    def transport(profile, payload):
        return {"choices": [{"message": {"content": content}}],
                "usage": usage or {"prompt_tokens": 10,
                                   "completion_tokens": 5,
                                   "total_tokens": 15}}
    return transport


def local_worker():
    return ProviderProfile("local-small", "http://127.0.0.1:8080/v1",
                           "qwen-small", kind="local_llama",
                           external=False, allow_private_data=True,
                           priority=0, role="worker")


def local_reasoner():
    return ProviderProfile("local-big", "http://127.0.0.1:8081/v1",
                           "qwen-big", kind="local_llama",
                           external=False, allow_private_data=True,
                           priority=5, role="reasoner")


def cloud_reasoner():
    return ProviderProfile("cloud", "https://example.invalid/v1", "big",
                           external=True, allow_private_data=False,
                           priority=10, role="reasoner",
                           price_prompt_per_1k=0.001,
                           price_completion_per_1k=0.002)


class RoleSelectionTests(unittest.TestCase):
    def test_worker_default_is_local_worker(self):
        router = Router([local_worker(), local_reasoner(), cloud_reasoner()],
                        transport=ok_transport())
        sel = router.select_detailed({"messages": []})
        self.assertEqual(sel["profile"].name, "local-small")
        self.assertEqual(sel["role"], "worker")
        self.assertFalse(sel["escalated"])

    def test_reasoner_prefers_local_reasoner_over_cloud(self):
        router = Router([local_worker(), local_reasoner(), cloud_reasoner()],
                        transport=ok_transport())
        sel = router.select_detailed(
            {"messages": [], "role": "reasoner", "allow_escalation": True,
             "current_provider": "local-small"})
        self.assertEqual(sel["profile"].name, "local-big")
        self.assertEqual(sel["role"], "reasoner")
        self.assertEqual(sel["switched_from"], "local-small")

    def test_signals_escalate_to_cloud_when_authorized(self):
        router = Router([local_worker(), cloud_reasoner()],
                        transport=ok_transport())
        sel = router.select_detailed(
            {"messages": [], "allow_escalation": True,
             "current_provider": "local-small",
             "escalation_signals": {"tool_parse_failures": 2}})
        self.assertEqual(sel["profile"].name, "cloud")
        self.assertTrue(sel["escalated"])
        self.assertIn("tool_parse_failures", sel["escalation_reason"])
        self.assertEqual(sel["switched_from"], "local-small")

    def test_each_signal_trips_escalation(self):
        for signals in ({"tool_parse_failures": 2}, {"loop_detected": True},
                        {"compile_failures": 3},
                        {"capability_missing": True},
                        {"context_overflow": True}):
            triggered, _r = escalation_triggered(signals)
            self.assertTrue(triggered, signals)
        for signals in ({"tool_parse_failures": 1},
                        {"compile_failures": 1}, {}):
            triggered, _r = escalation_triggered(signals)
            self.assertFalse(triggered, signals)

    def test_cloud_blocked_without_escalation_permission(self):
        router = Router([local_worker(), cloud_reasoner()],
                        transport=ok_transport())
        result = router.complete(
            {"messages": [{"role": "user", "content": "hi"}],
             "allow_escalation": False,
             "escalation_signals": {"loop_detected": True}})
        self.assertEqual(result["provider"], "local-small")
        self.assertIn("not authorized", result["routing_reason"])

    def test_privacy_gate_intact_under_escalation(self):
        router = Router([local_worker(), cloud_reasoner()],
                        transport=ok_transport())
        with self.assertRaises(PrivacyBlocked):
            router.complete(
                {"messages": [{"role": "tool", "tool_call_id": "1",
                               "content": "private file contents"}],
                 "allow_escalation": True,
                 "disclosure_policy": "local_only",
                 "escalation_signals": {"compile_failures": 5}})

    def test_operator_preferred_provider_wins(self):
        router = Router([local_worker(), local_reasoner()],
                        transport=ok_transport())
        sel = router.select_detailed(
            {"messages": [], "preferred_provider": "local-big",
             "current_provider": "local-small"})
        self.assertEqual(sel["profile"].name, "local-big")
        self.assertEqual(sel["switched_from"], "local-small")

    def test_review_kind_selects_reasoner_as_verifier_role(self):
        router = Router([local_worker(), local_reasoner()],
                        transport=ok_transport())
        sel = router.select_detailed({"messages": [], "kind": "review"})
        self.assertEqual(sel["profile"].name, "local-big")
        self.assertEqual(sel["role"], "verifier")

    def test_context_overflow_detected_from_estimate(self):
        worker = local_worker()
        worker.context_limit = 1000
        reasoner = local_reasoner()
        reasoner.context_limit = 100000
        router = Router([worker, reasoner], transport=ok_transport())
        sel = router.select_detailed(
            {"messages": [], "context_tokens_est": 5000})
        self.assertEqual(sel["profile"].name, "local-big")
        self.assertIn("context_overflow", sel["escalation_reason"])


class ContentParserTests(unittest.TestCase):
    def test_tool_calling_tag_format(self):
        calls, cleaned, failures = parse_content_tool_calls(
            '<tool-calling>{"name": "read_file", "arguments": '
            '{"path": "calc.py"}}</tool-calling>', TOOL_NAMES)
        self.assertEqual(failures, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "read_file")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),
                         {"path": "calc.py"})
        self.assertEqual(cleaned, "")

    def test_tool_call_tag_format_with_prose(self):
        calls, cleaned, failures = parse_content_tool_calls(
            'Let me check.\n<tool_call>{"name": "list_files", '
            '"arguments": {}}</tool_call>', TOOL_NAMES)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cleaned, "Let me check.")

    def test_fenced_json_format(self):
        calls, cleaned, failures = parse_content_tool_calls(
            '```json\n{"name": "write_file", "arguments": '
            '{"path": "a.txt", "content": "x"}}\n```', TOOL_NAMES)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "write_file")
        self.assertEqual(cleaned, "")

    def test_bare_json_format(self):
        calls, cleaned, failures = parse_content_tool_calls(
            '{"name": "read_file", "arguments": {"path": "b.py"}}',
            TOOL_NAMES)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cleaned, "")

    def test_arguments_as_json_string_accepted(self):
        calls, _c, failures = parse_content_tool_calls(
            '<tool_call>{"name": "read_file", "arguments": '
            '"{\\"path\\": \\"c.py\\"}"}</tool_call>', TOOL_NAMES)
        self.assertEqual(len(calls), 1)
        self.assertEqual(failures, 0)

    def test_invalid_json_rejected_and_counted(self):
        calls, _c, failures = parse_content_tool_calls(
            '<tool-calling>{not json</tool-calling>', TOOL_NAMES)
        self.assertEqual(calls, [])
        self.assertEqual(failures, 1)

    def test_unknown_tool_rejected_and_counted(self):
        calls, _c, failures = parse_content_tool_calls(
            '<tool_call>{"name": "rm_rf", "arguments": {}}</tool_call>',
            TOOL_NAMES)
        self.assertEqual(calls, [])
        self.assertEqual(failures, 1)

    def test_non_object_arguments_rejected(self):
        calls, _c, failures = parse_content_tool_calls(
            '<tool_call>{"name": "read_file", "arguments": '
            '["path"]}</tool_call>', TOOL_NAMES)
        self.assertEqual(calls, [])
        self.assertEqual(failures, 1)

    def test_plain_prose_untouched(self):
        calls, cleaned, failures = parse_content_tool_calls(
            "The answer is 42.", TOOL_NAMES)
        self.assertEqual(calls, [])
        self.assertEqual(cleaned, "The answer is 42.")
        self.assertEqual(failures, 0)

    def test_per_turn_cap(self):
        content = "".join(
            '<tool_call>{"name": "list_files", "arguments": {}}'
            '</tool_call>' for _ in range(12))
        calls, _c, failures = parse_content_tool_calls(content, TOOL_NAMES)
        self.assertEqual(len(calls), 8)
        self.assertEqual(failures, 4)

    def test_router_marks_content_parsed_source(self):
        router = Router([local_worker()], transport=ok_transport(
            '<tool-calling>{"name": "list_files", "arguments": {}}'
            '</tool-calling>'))
        result = router.complete({"messages": [], "tools": TOOLS})
        self.assertEqual(result["tool_call_source"], "content_parsed")
        self.assertEqual(result["tool_parse_failures"], 0)
        self.assertEqual(len(result["message"]["tool_calls"]), 1)
        self.assertIsNone(result["message"]["content"])

    def test_router_structured_calls_stay_authoritative(self):
        def transport(profile, payload):
            return {"choices": [{"message": {
                "content": '<tool_call>{"name": "list_files", '
                           '"arguments": {}}</tool_call>',
                "tool_calls": [{"id": "s1", "type": "function",
                                "function": {"name": "read_file",
                                             "arguments": "{}"}}]}}],
                "usage": {}}
        router = Router([local_worker()], transport=transport)
        result = router.complete({"messages": [], "tools": TOOLS})
        self.assertEqual(result["tool_call_source"], "structured")
        self.assertEqual(
            result["message"]["tool_calls"][0]["function"]["name"],
            "read_file")


class _SSEHandler(BaseHTTPRequestHandler):
    stream_ok = True

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if payload.get("stream"):
            if not self.stream_ok:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"stream unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            time.sleep(0.05)
            chunks = [
                {"choices": [{"delta": {"content": "Hel"}}]},
                {"choices": [{"delta": {"content": "lo"}}]},
                {"choices": [{"delta": {"tool_calls": [{
                    "index": 0, "id": "tc1",
                    "function": {"name": "list_files",
                                 "arguments": "{"}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{
                    "index": 0,
                    "function": {"arguments": "}"}}]}}]},
                {"choices": [],
                 "usage": {"prompt_tokens": 20, "completion_tokens": 4,
                           "total_tokens": 24},
                 "timings": {"prompt_ms": 12.5,
                             "prompt_per_second": 1600.0,
                             "predicted_per_second": 42.0}},
            ]
            for chunk in chunks:
                self.wfile.write(("data: %s\n\n" % json.dumps(chunk)
                                  ).encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            return
        body = json.dumps({
            "choices": [{"message": {"content": "non-stream reply"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                      "total_tokens": 5}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class StreamingTests(unittest.TestCase):
    def setUp(self):
        _SSEHandler.stream_ok = True
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        port = self.server.server_address[1]
        self.profile = ProviderProfile(
            "local", "http://127.0.0.1:%d/v1" % port, "fake",
            external=False, role="worker")

    def test_streaming_ttft_and_timings(self):
        router = Router([self.profile])  # default transport: streaming
        result = router.complete({"messages": [], "tools": TOOLS})
        self.assertIsNotNone(result["ttft_s"])
        self.assertGreaterEqual(result["ttft_s"], 0.04)
        self.assertEqual(result["prompt_ms"], 12.5)
        self.assertEqual(result["prompt_per_second"], 1600.0)
        self.assertEqual(result["tokens_per_sec"], 42.0)
        self.assertFalse(result["stream_fallback"])
        self.assertEqual(result["message"]["content"], "Hello")
        calls = result["message"]["tool_calls"]
        self.assertEqual(calls[0]["function"]["name"], "list_files")
        self.assertEqual(calls[0]["function"]["arguments"], "{}")
        self.assertEqual(result["tool_call_source"], "structured")

    def test_stream_failure_falls_back_honestly(self):
        _SSEHandler.stream_ok = False
        router = Router([self.profile])
        result = router.complete({"messages": []})
        self.assertTrue(result["stream_fallback"])
        self.assertIsNone(result["ttft_s"])
        self.assertEqual(result["message"]["content"], "non-stream reply")


class MidMissionSwitchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def _switching_router(self):
        state = {"reasoner_calls": 0}

        def transport(profile, payload):
            if "tools" not in payload:
                return {"choices": [{"message": {"content": "no plan"}}],
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2}}
            if profile.name == "local-small":
                # Worker emits broken content tool calls.
                return {"choices": [{"message": {
                    "content": "<tool-calling>{broken json</tool-calling>"}}],
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15}}
            state["reasoner_calls"] += 1
            if state["reasoner_calls"] == 1:
                message = {"content": None, "tool_calls": [{
                    "id": "w1", "type": "function",
                    "function": {"name": "write_file",
                                 "arguments": json.dumps(
                                     {"path": "out.txt",
                                      "content": "done\n"})}}]}
            else:
                message = {"content": "Wrote out.txt."}
            return {"choices": [{"message": message}],
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15}}
        return Router([local_worker(), local_reasoner()],
                      transport=transport, store=self.store)

    def test_switch_preserves_state_and_identity(self):
        router = self._switching_router()
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=router,
                          profile=policy.CapabilityProfile(
                              allow_escalation=True))
        job_id = runtime.create_job(
            "write out.txt",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}])
        system_before = self.store.get_job(job_id)["messages"][0]["content"]
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        # Identity: the system prompt is byte-identical across the
        # switch — persona lives in the store, not the provider.
        self.assertEqual(job["messages"][0]["content"], system_before)
        # Task state carried over: parse corrections and the tool
        # result are all in the same message history.
        contents = [str(m.get("content") or "") for m in job["messages"]]
        self.assertTrue(any("tool call parse failed" in c
                            for c in contents))
        self.assertTrue(any(m.get("role") == "tool"
                            for m in job["messages"]))
        # The switch is recorded and receipt-visible.
        switches = [e for e in self.store.list_events(job_id)
                    if e["kind"] == "model_switch"]
        self.assertTrue(switches)
        self.assertEqual(switches[0]["data"]["from"], "local-small")
        self.assertEqual(switches[0]["data"]["to"], "local-big")
        with self.store._lock:
            rows = self.store._conn.execute(
                "SELECT provider, role, switched_from FROM usage"
                " WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        providers = [r[0] for r in rows]
        self.assertIn("local-small", providers)
        self.assertIn("local-big", providers)
        big_rows = [r for r in rows if r[0] == "local-big"]
        self.assertEqual(big_rows[0][2], "local-small")
        self.assertEqual(big_rows[0][1], "reasoner")

    def test_operator_switch_model_honored(self):
        router = self._switching_router()
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=router,
                          profile=policy.CapabilityProfile(
                              allow_escalation=True))
        job_id = runtime.create_job("write out.txt",
                                    plan_with_provider=False)
        bad = runtime.switch_model(job_id, "no-such-provider")
        self.assertFalse(bad["ok"])
        good = runtime.switch_model(job_id, "local-big")
        self.assertTrue(good["ok"])
        job = runtime.run_job(job_id)
        latest = self.store.latest_usage(job_id)
        self.assertEqual(latest["provider"], "local-big")
        switches = [e for e in self.store.list_events(job_id)
                    if e["kind"] == "model_switch"]
        self.assertTrue(any(e["data"]["reason"] ==
                            "operator-forced switch" for e in switches))


class ContextOverflowRecoveryTests(unittest.TestCase):
    """Found by the Phase A.1 live benchmark: context assembly
    budgeted messages alone (8000 est) against an 8192 window,
    so tool schemas + output reservation pushed the prompt over
    the limit; the server 400 then burned the retry budget
    without compacting. The runtime now budgets from the
    selected profile's context limit and compacts on overflow."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def test_context_limit_for_selected_profile(self):
        worker = local_worker()
        worker.context_limit = 8192
        router = Router([worker], transport=ok_transport())
        self.assertEqual(router.context_limit_for({"messages": []}), 8192)

    def test_overflow_compacts_instead_of_burning_retries(self):
        state = {"task_calls": 0}

        def transport(profile, payload):
            if "tools" not in payload:
                return {"choices": [{"message": {"content": "no plan"}}],
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2}}
            state["task_calls"] += 1
            if state["task_calls"] <= 2:
                raise ProviderError(
                    "provider HTTP 400: the request exceeds the "
                    "available context size, try increasing it")
            if state["task_calls"] == 3:
                message = {"content": None, "tool_calls": [{
                    "id": "w1", "type": "function",
                    "function": {"name": "write_file",
                                 "arguments": json.dumps(
                                     {"path": "out.txt",
                                      "content": "done\n"})}}]}
            else:
                message = {"content": "Wrote out.txt."}
            return {"choices": [{"message": message}],
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15}}

        worker = local_worker()
        worker.context_limit = 8192
        router = Router([worker], transport=transport, store=self.store)
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=router,
                          profile=policy.CapabilityProfile(
                              allow_escalation=True))
        job_id = runtime.create_job(
            "write out.txt",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}],
            budgets={"max_retries": 1})
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["retries"], 0)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("context_overflow", kinds)
        self.assertIn("context_compacted", kinds)

    def test_provider_config_error_fails_fast_without_burning_retries(self):
        # Found by the Deliverable-B cloud validation: OpenRouter
        # answered HTTP 404 "No endpoints found that support tool
        # use" for the configured model; the runtime retried the
        # unhealable configuration error until the retry budget
        # exhausted. Configuration statuses now fail fast.
        def transport(profile, payload):
            if "tools" not in payload:
                return {"choices": [{"message": {"content": "no plan"}}],
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2}}
            raise ProviderError(
                "provider HTTP 404: No endpoints found that "
                "support tool use", status=404)

        worker = local_worker()
        router = Router([worker], transport=transport, store=self.store)
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=router,
                          profile=policy.CapabilityProfile(
                              allow_escalation=True))
        job_id = runtime.create_job(
            "write out.txt",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}],
            budgets={"max_retries": 3})
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("provider configuration error", job["error"])
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["retries"], 0)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("provider_config_error", kinds)


class ModelReviewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")

    def test_review_never_replaces_deterministic_verification(self):
        def provider(request):
            if request.get("kind") == "review":
                return {"message": {"content": "Looks perfect to me."},
                        "usage": {"prompt_tokens": 5,
                                  "completion_tokens": 5,
                                  "total_tokens": 10},
                        "provider": "mock", "model": "mock-1",
                        "role": "verifier"}
            return {"message": {"content": "All done."},
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5,
                              "total_tokens": 10},
                    "provider": "mock", "model": "mock-1"}
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "write out.txt",
            criteria=[{"type": "file_exists", "path": "out.txt"}],
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        review = runtime.model_review(job_id)
        self.assertTrue(review["ok"])
        self.assertTrue(review["advisory_only"])
        self.assertFalse(review["verified"])
        # The glowing review changed nothing.
        self.assertEqual(self.store.get_job(job_id)["status"], "reported")
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("model_review", kinds)
        # Deterministic verification still fails on the missing file.
        job = runtime.verify_job(job_id)
        self.assertNotEqual(job["status"], "verified_complete")
        # Once the file really exists, only verify_job completes it.
        workspace = self.store.get_job(job_id)["workspace"]
        with open(os.path.join(workspace, "out.txt"), "w") as f:
            f.write("real\n")
        review = runtime.model_review(job_id)
        self.assertTrue(review["ok"])
        self.assertEqual(self.store.get_job(job_id)["status"], "reported")
        job = runtime.verify_job(job_id)
        self.assertEqual(job["status"], "verified_complete")


class NormalizeMessagesTests(unittest.TestCase):
    """Strict local chat templates (Qwen via llama.cpp --jinja)
    reject more than one system message; the router normalizes
    before sending (found by the Phase A.1 live smoke)."""

    def test_leading_system_messages_merge(self):
        msgs = [
            {"role": "system", "content": "policy"},
            {"role": "system", "content": "state"},
            {"role": "system", "content": "excerpts"},
            {"role": "user", "content": "go"},
        ]
        out = router_mod.normalize_messages(msgs)
        self.assertEqual([m["role"] for m in out], ["system", "user"])
        self.assertEqual(out[0]["content"], "policy\n\nstate\n\nexcerpts")

    def test_user_turn_guaranteed_after_compaction(self):
        # Qwen3.5's template raises "No user query found in
        # messages" when compaction leaves system + tool groups
        # only (switch benchmark, HTTP 500 x2). Normalization
        # must guarantee a user turn.
        msgs = [
            {"role": "system", "content": "policy"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "x"}]},
            {"role": "tool", "tool_call_id": "x",
             "content": "result"},
        ]
        out = router_mod.normalize_messages(msgs)
        self.assertEqual([m["role"] for m in out],
                         ["system", "user", "assistant", "tool"])

    def test_mid_conversation_system_becomes_user(self):
        msgs = [
            {"role": "system", "content": "policy"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "ok"},
            {"role": "system", "content": "note"},
        ]
        out = router_mod.normalize_messages(msgs)
        self.assertEqual([m["role"] for m in out],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(out[3]["content"], "[system] note")

    def test_tool_structure_untouched_and_no_mutation(self):
        tool_msg = {"role": "tool", "tool_call_id": "x",
                    "content": "result"}
        msgs = [{"role": "user", "content": "go"}, tool_msg]
        out = router_mod.normalize_messages(msgs)
        self.assertEqual(out[1], tool_msg)
        self.assertIsNot(out[1], tool_msg)


if __name__ == "__main__":
    unittest.main()
