"""Phase A.1 mission budgets: presets, per-dimension exhaustion,
authorize_more + resume, restart persistence, elapsed accumulation,
tool-execution and concurrent-worker caps, unknown-usage honesty.
Fake providers only — no live model calls.
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering.runtime import BUDGET_PRESETS, Runtime
from hub.engineering.store import Store


def tool_call(name, args, cid):
    return {"content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def looping_provider(usage=None, cost=None, sleep_s=0.0):
    """Provider that always asks for list_files (distinct ids)."""
    state = {"i": 0}

    def provider(request):
        if "tools" not in request:
            return {"message": {"content": "no plan"},
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                              "total_tokens": 0},
                    "provider": "mock", "model": "mock-1"}
        if sleep_s:
            time.sleep(sleep_s)
        state["i"] += 1
        result = {"message": tool_call("list_files", {},
                                       "c%d" % state["i"]),
                  "usage": usage or {"prompt_tokens": 10,
                                     "completion_tokens": 5,
                                     "total_tokens": 15},
                  "provider": "mock", "model": "mock-1"}
        if cost is not None:
            result["cost"] = cost
        return result
    provider.state = state
    return provider


class BudgetTestBase(unittest.TestCase):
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

    def assert_exhausted(self, job, dimension):
        self.assertEqual(job["status"], "budget_exhausted")
        self.assertEqual(job["exhausted_dimension"], dimension)
        status = self.store.budget_status(job["id"])
        self.assertEqual(status["exhausted_dimension"], dimension)
        events = [e for e in self.store.list_events(job["id"])
                  if e["kind"] == "budget_exhausted"]
        self.assertTrue(events)
        self.assertEqual(events[-1]["data"]["dimension"], dimension)
        # Exhaustion checkpoints before pausing.
        self.assertIsNotNone(self.store.latest_checkpoint(job["id"]))


class NegativeResultRetryTests(BudgetTestBase):
    """A tool that runs and reports a negative result (failing
    tests, nonzero exit) is iteration signal, not a harness
    failure: it must not burn the retry budget. Found by the
    Phase A.1 live benchmark, where three failing test runs
    exhausted a debugging mission."""

    def test_failing_tests_do_not_exhaust_retries(self):
        state = {"i": 0}

        def provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 0,
                                  "completion_tokens": 0,
                                  "total_tokens": 0},
                        "provider": "mock", "model": "mock-1"}
            state["i"] += 1
            if state["i"] <= 4:
                return {"message": tool_call(
                            "run_tests", {}, "c%d" % state["i"]),
                        "usage": {"prompt_tokens": 10,
                                  "completion_tokens": 5,
                                  "total_tokens": 15},
                        "provider": "mock", "model": "mock-1"}
            return {"message": {"content": "tests still failing; "
                                            "reporting honestly"},
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1"}

        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "run the tests",
            criteria=["command:python3 -m unittest discover -s tests"],
            budgets={"max_calls": 10, "max_retries": 1},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        # Four failing test runs (exit 5: no tests dir) must not
        # exhaust the 1-retry budget; the mission ends reported
        # (criterion unmet), not budget_exhausted on retries.
        self.assertNotEqual(job["status"], "budget_exhausted")
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["retries"], 0)
        self.assertGreaterEqual(status["used"]["tool_executions"], 4)


class MissingBinaryAndLoopTests(BudgetTestBase):
    """Found by the Phase A.1 live benchmark: a worker alternating
    two failing calls (run_python ImportError / run_command with a
    missing `python` binary) burned the retry budget on
    unrecoverable missing-binary results, and consecutive-only
    loop detection never tripped on the A,B,A,B cycle."""

    def test_missing_binary_after_recovery_is_feedback_not_retry(self):
        state = {"i": 0}

        def provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 0,
                                  "completion_tokens": 0,
                                  "total_tokens": 0},
                        "provider": "mock", "model": "mock-1"}
            state["i"] += 1
            if state["i"] <= 4:
                return {"message": tool_call(
                            "run_command",
                            {"argv": ["definitely-missing-binary-xyz"]},
                            "c%d" % state["i"]),
                        "usage": {"prompt_tokens": 10,
                                  "completion_tokens": 5,
                                  "total_tokens": 15},
                        "provider": "mock", "model": "mock-1"}
            return {"message": {"content": "binary unavailable; "
                                            "reporting honestly"},
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1"}

        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "run the thing",
            criteria=["file:artifacts/report.md"],
            budgets={"max_calls": 10, "max_retries": 1},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assertNotEqual(job["status"], "budget_exhausted")
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["retries"], 0)

    def test_validation_errors_do_not_burn_retries(self):
        # read_file with an escaping path is a tool validation
        # rejection (model feedback), not a harness failure.
        state = {"i": 0}

        def provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 0,
                                  "completion_tokens": 0,
                                  "total_tokens": 0},
                        "provider": "mock", "model": "mock-1"}
            state["i"] += 1
            if state["i"] <= 4:
                return {"message": tool_call(
                            "read_file", {"path": "/etc/passwd"},
                            "c%d" % state["i"]),
                        "usage": {"prompt_tokens": 10,
                                  "completion_tokens": 5,
                                  "total_tokens": 15},
                        "provider": "mock", "model": "mock-1"}
            return {"message": {"content": "path rejected; "
                                            "reporting honestly"},
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1"}

        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "read a file",
            criteria=["file:artifacts/report.md"],
            budgets={"max_calls": 10, "max_retries": 1},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assertNotEqual(job["status"], "budget_exhausted")
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["retries"], 0)

    def test_alternating_calls_trip_loop_correction(self):
        state = {"i": 0}

        def provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 0,
                                  "completion_tokens": 0,
                                  "total_tokens": 0},
                        "provider": "mock", "model": "mock-1"}
            state["i"] += 1
            if state["i"] > 12:
                return {"message": {"content": "stopping"},
                        "usage": {"prompt_tokens": 10,
                                  "completion_tokens": 5,
                                  "total_tokens": 15},
                        "provider": "mock", "model": "mock-1"}
            if state["i"] % 2:
                call = tool_call("list_files", {}, "c%d" % state["i"])
            else:
                call = tool_call("run_command",
                                 {"argv": ["definitely-missing-binary-xyz"]},
                                 "c%d" % state["i"])
            return {"message": call,
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1"}

        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "alternate forever",
            criteria=["file:artifacts/report.md"],
            budgets={"max_calls": 30, "max_retries": 5},
            plan_with_provider=False)
        runtime.run_job(job_id)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("loop_correction", kinds)


class PresetTests(BudgetTestBase):
    def test_default_preset_is_standard(self):
        runtime = self.make_runtime(looping_provider())
        job_id = runtime.create_job("preset check",
                                    plan_with_provider=False)
        config = self.store.get_job(job_id)["config"]
        self.assertEqual(config["budget_preset"], "standard")
        self.assertEqual(config["budgets"], BUDGET_PRESETS["standard"])

    def test_named_presets_and_explicit_overrides(self):
        runtime = self.make_runtime(looping_provider())
        quick = runtime.create_job("quick", budget_preset="quick",
                                   plan_with_provider=False)
        self.assertEqual(
            self.store.get_job(quick)["config"]["budgets"]["max_calls"], 15)
        deep = runtime.create_job("deep", budget_preset="deep",
                                  budgets={"max_calls": 7},
                                  plan_with_provider=False)
        budgets = self.store.get_job(deep)["config"]["budgets"]
        self.assertEqual(budgets["max_calls"], 7)  # override wins
        self.assertEqual(budgets["max_tool_executions"], 1000)

    def test_bridge_style_partial_budgets_merge_over_preset(self):
        runtime = self.make_runtime(looping_provider())
        job_id = runtime.create_job(
            "bridge", budgets={"max_calls": 12,
                               "max_output_tokens": 6000,
                               "max_cost": None},
            plan_with_provider=False)
        budgets = self.store.get_job(job_id)["config"]["budgets"]
        self.assertEqual(budgets["max_calls"], 12)
        self.assertEqual(budgets["max_output_tokens"], 6000)
        self.assertEqual(budgets["max_input_tokens"], 400000)
        self.assertEqual(budgets["max_concurrent_workers"], 2)

    def test_unknown_preset_rejected(self):
        runtime = self.make_runtime(looping_provider())
        with self.assertRaises(ValueError):
            runtime.create_job("bad preset", budget_preset="huge",
                               plan_with_provider=False)


class ExhaustionTests(BudgetTestBase):
    def test_calls_dimension(self):
        runtime = self.make_runtime(looping_provider())
        job_id = runtime.create_job("calls", budgets={"max_calls": 1},
                                    plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "calls")

    def test_input_tokens_dimension(self):
        provider = looping_provider(
            usage={"prompt_tokens": 100, "completion_tokens": 1,
                   "total_tokens": 101})
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "input", budgets={"max_input_tokens": 150},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "input_tokens")
        status = self.store.budget_status(job_id)
        self.assertGreaterEqual(status["used"]["input_tokens"], 150)

    def test_output_tokens_dimension(self):
        provider = looping_provider(
            usage={"prompt_tokens": 1, "completion_tokens": 100,
                   "total_tokens": 101})
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "output", budgets={"max_output_tokens": 150},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "output_tokens")

    def test_cost_dimension(self):
        provider = looping_provider(cost=0.6)
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "cost", budgets={"max_cost": 1.0}, plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "cost")
        status = self.store.budget_status(job_id)
        self.assertGreaterEqual(status["used"]["cost"], 1.0)

    def test_seconds_dimension(self):
        provider = looping_provider(sleep_s=0.15)
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "seconds", budgets={"max_seconds": 0.1},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "seconds")
        status = self.store.budget_status(job_id)
        self.assertGreaterEqual(status["used"]["seconds"], 0.1)

    def test_tool_executions_dimension(self):
        def provider(request):
            return {"message": {"content": None, "tool_calls": [
                {"id": "a", "type": "function",
                 "function": {"name": "list_files", "arguments": "{}"}},
                {"id": "b", "type": "function",
                 "function": {"name": "list_files", "arguments": "{}"}}]},
                "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                          "total_tokens": 2},
                "provider": "mock", "model": "mock-1"}
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "tools", budgets={"max_tool_executions": 1},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "tool_executions")
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["tool_executions"], 1)
        # The unexecuted call persists as pending for resume.
        self.assertEqual(len(job["pending"]), 1)
        self.assertEqual(job["pending"][0]["id"], "b")

    def test_retries_dimension(self):
        def provider(request):
            raise RuntimeError("provider down")
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "retries", budgets={"max_retries": 1},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "retries")
        status = self.store.budget_status(job_id)
        self.assertEqual(status["used"]["retries"], 1)
        self.assertEqual(status["used"]["calls"], 2)

    def test_unknown_usage_does_not_exhaust_token_budgets(self):
        def provider(request):
            return {"message": {"content": "done, usage unknown"},
                    "usage": {}, "provider": "mock", "model": "mock-1"}
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job(
            "unknown usage",
            budgets={"max_input_tokens": 1, "max_output_tokens": 1,
                     "max_cost": 0.01},
            plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        status = self.store.budget_status(job_id)
        self.assertIsNone(status["used"]["input_tokens"])
        self.assertIsNone(status["used"]["output_tokens"])
        self.assertIsNone(status["used"]["cost"])
        self.assertIsNone(status["exhausted_dimension"])


class AuthorizeAndPersistTests(BudgetTestBase):
    def test_authorize_more_then_resume_continues(self):
        state = {"i": 0}

        def provider(request):
            state["i"] += 1
            if state["i"] <= 2:
                return {"message": tool_call("list_files", {},
                                             "c%d" % state["i"]),
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2},
                        "provider": "mock", "model": "mock-1"}
            return {"message": {"content": "finished"},
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "mock", "model": "mock-1"}
        runtime = self.make_runtime(provider)
        job_id = runtime.create_job("authorize",
                                    budgets={"max_calls": 1},
                                    plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "calls")
        calls_before = self.store.budget_status(job_id)["used"]["calls"]
        status = runtime.authorize_more(job_id, {"calls": 5})
        self.assertEqual(status["limits"]["calls"], 6)
        self.assertIsNone(status["exhausted_dimension"])
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("budget_authorized", kinds)
        job = runtime.resume(job_id)
        self.assertEqual(job["status"], "reported")
        # Counters continued, never reset.
        status = self.store.budget_status(job_id)
        self.assertGreater(status["used"]["calls"], calls_before)
        self.assertEqual(status["used"]["calls"], 3)

    def test_counters_persist_across_restart(self):
        def writing_provider():
            state = {"i": 0}

            def provider(request):
                state["i"] += 1
                return {"message": tool_call(
                    "write_file",
                    {"path": "f%d.txt" % state["i"], "content": "x"},
                    "w%d" % state["i"]),
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "mock", "model": "mock-1"}
            return provider
        runtime = self.make_runtime(writing_provider())
        job_id = runtime.create_job("persist", budgets={"max_calls": 1},
                                    plan_with_provider=False)
        job = runtime.run_job(job_id)
        self.assert_exhausted(job, "calls")
        before = self.store.budget_status(job_id)
        # Simulated restart: fresh Store + Runtime on the same DB.
        self.store.close()
        store2 = Store(self.root)
        self.addCleanup(store2.close)
        after = store2.budget_status(job_id)
        self.assertEqual(after["used"]["calls"], before["used"]["calls"])
        self.assertEqual(after["used"]["tool_executions"],
                         before["used"]["tool_executions"])
        self.assertEqual(after["exhausted_dimension"], "calls")
        self.assertGreaterEqual(after["elapsed_seconds"],
                                before["elapsed_seconds"])
        runtime2 = Runtime(store2, data_dir=self.data_dir,
                           provider=writing_provider())
        runtime2.authorize_more(job_id, {"max_calls": 10})
        job = runtime2.resume(job_id)
        # Looping provider exhausts again at the raised limit —
        # counters kept counting from the pre-restart value.
        self.assertEqual(job["status"], "budget_exhausted")
        final = store2.budget_status(job_id)
        self.assertEqual(final["used"]["calls"], 11)

    def test_elapsed_accumulates_across_segments(self):
        job_id = self.store.create_job("elapsed")
        self.store.begin_runtime_segment(job_id, now=1000.0)
        self.assertAlmostEqual(
            self.store.elapsed_seconds(job_id, now=1010.0), 10.0)
        self.store.end_runtime_segment(job_id, now=1010.0)
        # Paused time does not count.
        self.assertAlmostEqual(
            self.store.elapsed_seconds(job_id, now=5000.0), 10.0)
        self.store.begin_runtime_segment(job_id, now=5000.0)
        self.store.end_runtime_segment(job_id, now=5005.0)
        self.assertAlmostEqual(
            self.store.elapsed_seconds(job_id, now=9000.0), 15.0)

    def test_resume_without_authorize_reexhausts(self):
        runtime = self.make_runtime(looping_provider())
        job_id = runtime.create_job("no authorize",
                                    budgets={"max_calls": 1},
                                    plan_with_provider=False)
        runtime.run_job(job_id)
        job = runtime.resume(job_id)
        self.assert_exhausted(job, "calls")
        self.assertEqual(
            self.store.budget_status(job_id)["used"]["calls"], 1)


class ConcurrentWorkerTests(BudgetTestBase):
    def test_delegate_cap_enforced_and_released(self):
        def provider(request):
            return {"message": {"content": "child done"},
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "mock", "model": "mock-1"}
        runtime = self.make_runtime(provider)
        parent_id = runtime.create_job(
            "parent", budgets={"max_concurrent_workers": 1},
            plan_with_provider=False)
        first = runtime.delegate(parent_id, "child one", run_child=False)
        self.assertTrue(first["ok"])
        second = runtime.delegate(parent_id, "child two", run_child=False)
        self.assertFalse(second["ok"])
        self.assertEqual(second["dimension"], "concurrent_workers")
        status = self.store.budget_status(parent_id)
        self.assertEqual(status["used"]["concurrent_workers"], 1)
        # Once the first child finishes, the slot frees.
        runtime.run_job(first["child_job_id"])
        third = runtime.delegate(parent_id, "child three",
                                 run_child=False)
        self.assertTrue(third["ok"])


if __name__ == "__main__":
    unittest.main()
