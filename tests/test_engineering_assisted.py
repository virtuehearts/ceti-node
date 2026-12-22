"""Assisted mode: grammar constraint + fallback, repair layer,
criteria-met early exit, progress guard, deterministic router,
claim check, delegate workspace sharing, flag-off identity.

The assisted layer is Python around the model: it makes format
errors impossible or repairable, finishes tasks whose criteria
are already met, and runs mechanical first steps
deterministically. Judgment stays with the model. These tests
pin every mechanism and the flag-off no-op guarantee.
"""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import assisted, router as router_mod, tools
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


def task_requests(provider):
    return [r for r in provider.state["requests"] if "tools" in r]


class GrammarUnitTests(unittest.TestCase):
    def test_response_format_shape(self):
        rf = assisted.build_response_format(tools.tool_schemas())
        schema = rf["json_schema"]["schema"]
        self.assertEqual(set(schema["properties"]),
                         {"calls", "finish"})
        self.assertFalse(schema["additionalProperties"])
        required_any = [set(v["required"]) for v in schema["anyOf"]]
        self.assertIn({"calls"}, required_any)
        self.assertIn({"finish"}, required_any)
        calls_variant = schema["properties"]["calls"]
        self.assertEqual(calls_variant["minItems"], 1)
        tool_variants = calls_variant["items"]["anyOf"]
        names = [v["properties"]["tool"]["const"]
                 for v in tool_variants]
        self.assertEqual(set(names), set(tools.REGISTRY))
        read_variant = [v for v in tool_variants
                        if v["properties"]["tool"]["const"]
                        == "read_file"][0]
        args = read_variant["properties"]["arguments"]
        self.assertIn("path", args["required"])
        self.assertFalse(args["additionalProperties"])

    def test_envelope_parse(self):
        calls, finish = assisted.parse_envelope(
            '{"calls": [{"tool": "read_file", '
            '"arguments": {"path": "a.txt"}}]}')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "read_file")
        self.assertIsNone(finish)
        calls, finish = assisted.parse_envelope(
            '{"finish": "all done"}')
        self.assertEqual(calls, [])
        self.assertEqual(finish, "all done")
        self.assertEqual(assisted.parse_envelope("not json"), ([], None))
        self.assertEqual(assisted.parse_envelope(None), ([], None))
        self.assertEqual(assisted.parse_envelope('{"x": 1}'), ([], None))

    def test_contract_names_tools_and_envelope(self):
        text = assisted.contract_text(tools.tool_schemas())
        self.assertIn('"calls"', text)
        self.assertIn('"finish"', text)
        self.assertIn("read_file", text)


class RepairUnitTests(unittest.TestCase):
    def setUp(self):
        self.specs = list(tools.REGISTRY.values())

    def test_extract_bare_json_in_prose(self):
        content = ('I will read it now. {"tool": "read_file", '
                   '"arguments": {"path": "a.txt"}} done.')
        calls, _notes = assisted.extract_calls_lenient(content, self.specs)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "read_file")

    def test_extract_fenced_and_function_shape(self):
        content = '```json\n{"function": {"name": "list_files", "arguments": {"path": "docs"}}}\n```'
        calls, _notes = assisted.extract_calls_lenient(content, self.specs)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "list_files")

    def test_extract_bare_args_inference_unique(self):
        calls, notes = assisted.extract_calls_lenient(
            '{"pattern": "TODO"}', self.specs)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "search_code")
        self.assertTrue(any("inferred" in n for n in notes))

    def test_extract_ambiguous_args_no_inference(self):
        # {"path": ...} fits read_file and list_files: refuse.
        calls, _notes = assisted.extract_calls_lenient(
            '{"path": "a.txt"}', self.specs)
        self.assertEqual(calls, [])

    def test_repair_wrong_arg_name(self):
        spec = tools.get_spec("read_file")
        fixed, repairs = assisted.repair_args(
            spec, {"file": "a.txt"}, {"named_files": ["a.txt"]})
        self.assertEqual(fixed, {"path": "a.txt"})
        self.assertTrue(any("renamed" in r for r in repairs))

    def test_repair_string_where_int(self):
        spec = tools.get_spec("git_log")
        fixed, repairs = assisted.repair_args(
            spec, {"limit": "5"}, {})
        self.assertEqual(fixed, {"limit": 5})
        self.assertTrue(any("coerced" in r for r in repairs))

    def test_repair_fill_pattern_from_context(self):
        spec = tools.get_spec("search_code")
        fixed, repairs = assisted.repair_args(
            spec, {}, {"search_term": "TODO", "named_files": ["a.py"]})
        self.assertEqual(fixed, {"pattern": "TODO"})
        self.assertTrue(any("filled pattern" in r for r in repairs))

    def test_repair_fill_path_single_file(self):
        spec = tools.get_spec("read_file")
        fixed, _repairs = assisted.repair_args(
            spec, {}, {"named_files": ["only.txt"]})
        self.assertEqual(fixed, {"path": "only.txt"})

    def test_repair_unrepairable_missing_path_many_files(self):
        spec = tools.get_spec("read_file")
        fixed, error = assisted.repair_args(
            spec, {}, {"named_files": ["a.txt", "b.txt"]})
        self.assertIsNone(fixed)
        self.assertIn("missing required argument: path", error)

    def test_repair_drops_unmappable_extra(self):
        spec = tools.get_spec("read_file")
        fixed, repairs = assisted.repair_args(
            spec, {"path": "a.txt", "banana": 1}, {})
        self.assertEqual(fixed, {"path": "a.txt"})
        self.assertTrue(any("dropped" in r for r in repairs))

    def test_strip_marker_leaked_into_arg_string(self):
        # Observed live (patched-LoRA rescore, wrong_args class):
        # a search pattern carrying a leaked tool-call marker.
        cleaned, notes = assisted.strip_arg_markers(
            {"pattern": "def quokka<tool_call>"})
        self.assertEqual(cleaned, {"pattern": "def quokka"})
        self.assertTrue(any("pattern" in n for n in notes))

    def test_strip_markers_nested_and_chat(self):
        cleaned, notes = assisted.strip_arg_markers(
            {"argv": ["run<|im_end|>", "plain"],
             "content": "<tool_call>{\"x\": 1}</tool_call>"})
        self.assertEqual(cleaned["argv"], ["run", "plain"])
        self.assertEqual(cleaned["content"], '{"x": 1}')
        self.assertEqual(len(notes), 2)

    def test_strip_markers_preserves_legitimate_brackets(self):
        args = {"content": "<div class=\"x\">a < b</div>",
                "pattern": "List<int>"}
        cleaned, notes = assisted.strip_arg_markers(args)
        self.assertEqual(cleaned, args)
        self.assertEqual(notes, [])

    def test_repair_strips_marker_before_validation(self):
        spec = tools.get_spec("search_code")
        fixed, repairs = assisted.repair_args(
            spec, {"pattern": "TODO</tool_call>"}, {})
        self.assertEqual(fixed, {"pattern": "TODO"})
        self.assertTrue(any("marker" in r for r in repairs))

    def test_repair_never_invents_judgment(self):
        spec = tools.get_spec("write_file")
        fixed, error = assisted.repair_args(
            spec, {"path": "a.txt"}, {"named_files": ["a.txt"]})
        self.assertIsNone(fixed)
        self.assertIn("content", error)

    def test_finish_response_format_shape(self):
        fmt = assisted.build_finish_response_format()
        schema = fmt["json_schema"]["schema"]
        self.assertEqual(fmt["json_schema"]["name"],
                         "assisted_finish")
        self.assertEqual(schema["required"], ["finish"])
        self.assertNotIn("calls", schema["properties"])
        self.assertFalse(schema["additionalProperties"])

    def test_degenerate_turn_detection(self):
        # Observed live: grammar turn collapses to braces +
        # whitespace. That is a format failure, not a claim.
        self.assertTrue(assisted.is_degenerate_turn(
            "{\n\n\n \t\t\t\t    \t\t\t\t       }"))
        self.assertTrue(assisted.is_degenerate_turn("{}"))
        self.assertTrue(assisted.is_degenerate_turn("   "))
        self.assertTrue(assisted.is_degenerate_turn(None))
        self.assertFalse(assisted.is_degenerate_turn(
            '{"finish": "The checksum is 7319."}'))
        self.assertFalse(assisted.is_degenerate_turn(
            "The file contains three lines."))

    def test_narrated_intent(self):
        self.assertTrue(assisted.looks_like_narrated_intent(
            "I will now read the file to check its contents."))
        self.assertFalse(assisted.looks_like_narrated_intent(
            "The file contains three lines."))
        self.assertFalse(assisted.looks_like_narrated_intent(None))


class RouterClassificationTests(unittest.TestCase):
    def test_supplied_diff_extraction_survives_objective_repeat(self):
        # The runtime objective concatenates goal/title/
        # description, gluing repeated prose onto the diff's
        # last context line. Extraction must bound the diff
        # block and fuzz-match polluted context lines against
        # the target file (live: patched-LoRA T09).
        with tempfile.TemporaryDirectory() as ws:
            with open(os.path.join(ws, "config.txt"),
                      "w", encoding="utf-8") as fh:
                fh.write("mode = draft\nowner = wren\n")
            goal = ("Apply this unified diff to config.txt, then "
                    "show me the resulting mode line:\n"
                    "@@ -1,2 +1,2 @@\n-mode = draft\n"
                    "+mode = final\n owner = wren")
            objective = "%s. %s %s" % (
                goal, "Apply a supplied unified diff", goal)
            classification = assisted.classify_objective(
                objective, ws)
            self.assertEqual(classification["kind"], "apply_diff")
            diff = json.loads(classification["steps"][0]
                              ["function"]["arguments"])["diff"]
            self.assertIn(" owner = wren\n", diff)
            self.assertNotIn("Apply a supplied", diff)



    def test_fix_tests_objective_reads_named_file_first(self):
        # Fix-shaped objectives naming an existing file read it
        # before running tests: reading is mechanical
        # preparation, the edit stays judgment.
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, "app"))
            with open(os.path.join(ws, "app", "pricing.py"),
                      "w", encoding="utf-8") as fh:
                fh.write("def price(x):\n    return x * 2\n")
            goal = ("The pricing tests are failing. Fix "
                    "app/pricing.py so the test suite passes, "
                    "and verify by running the tests.")
            classification = assisted.classify_objective(goal, ws)
            self.assertEqual(classification["kind"], "run_tests")
            names = [s["function"]["name"]
                     for s in classification["steps"]]
            self.assertEqual(names, ["read_file", "run_tests"])
            followups = assisted.followup_steps(
                classification,
                [("run_tests", '{"ok": false}', {})],
                text=goal, workspace=ws)
            self.assertEqual(
                [s["function"]["name"] for s in followups],
                ["read_file"])


class RouterGrammarTests(unittest.TestCase):
    def _router(self, transport, external=False):
        profile = router_mod.ProviderProfile(
            "test-local", "http://127.0.0.1:9/v1", "test-model",
            kind="local_llama" if not external else "openai_compat",
            external=external, allow_private_data=True, priority=0,
            context_limit=8192, role="worker")
        return router_mod.Router(profiles=[profile],
                                 transport=transport, stream=False)

    def _request(self):
        return {"messages": [{"role": "system", "content": "sys"},
                             {"role": "user", "content": "go"}],
                "tools": tools.tool_schemas(),
                "role": "worker",
                "disclosure_policy": "local_only",
                "assisted_mode": True,
                "response_format": assisted.build_response_format(
                    tools.tool_schemas())}

    def test_grammar_applied_and_envelope_parsed(self):
        seen = {}

        def transport(profile, payload):
            seen.update(payload)
            return {"choices": [{"message": {"content":
                    '{"calls": [{"tool": "read_file", '
                    '"arguments": {"path": "a.txt"}}]}'}}],
                    "usage": {"prompt_tokens": 5,
                              "completion_tokens": 7,
                              "total_tokens": 12}}

        result = self._router(transport).complete(self._request())
        self.assertIn("response_format", seen)
        self.assertNotIn("tools", seen)
        system = seen["messages"][0]["content"]
        self.assertIn("[assisted mode]", system)
        self.assertTrue(result["grammar_applied"])
        self.assertFalse(result["grammar_fallback"])
        self.assertEqual(result["tool_call_source"], "grammar")
        calls = result["message"]["tool_calls"]
        self.assertEqual(calls[0]["function"]["name"], "read_file")

    def test_grammar_rejected_falls_back_unconstrained(self):
        payloads = []

        def transport(profile, payload):
            payloads.append(payload)
            if len(payloads) == 1:
                raise router_mod.ProviderError(
                    "bad response_format", status=400)
            return {"choices": [{"message": {"content": "plain"}}],
                    "usage": {"prompt_tokens": 5,
                              "completion_tokens": 7,
                              "total_tokens": 12}}

        result = self._router(transport).complete(self._request())
        self.assertEqual(len(payloads), 2)
        self.assertIn("response_format", payloads[0])
        self.assertIn("tools", payloads[1])
        self.assertNotIn("response_format", payloads[1])
        self.assertFalse(result["grammar_applied"])
        self.assertTrue(result["grammar_fallback"])
        self.assertEqual(result["message"]["content"], "plain")

    def test_finish_only_turn_grammar_and_contract(self):
        seen = {}

        def transport(profile, payload):
            seen.update(payload)
            return {"choices": [{"message": {"content":
                    '{"finish": "Done: value is 42."}'}}],
                    "usage": {"prompt_tokens": 5,
                              "completion_tokens": 7,
                              "total_tokens": 12}}

        request = self._request()
        request["assisted_finish_only"] = True
        request["response_format"] = \
            assisted.build_finish_response_format()
        request["max_tokens"] = assisted.FINISH_MAX_TOKENS
        result = self._router(transport).complete(request)
        schema = seen["response_format"]["json_schema"]["schema"]
        self.assertEqual(schema["required"], ["finish"])
        self.assertEqual(seen["max_tokens"],
                         assisted.FINISH_MAX_TOKENS)
        system = seen["messages"][0]["content"]
        self.assertIn("criteria are already verified", system)
        self.assertTrue(result["grammar_applied"])
        self.assertEqual(result["message"]["content"],
                         "Done: value is 42.")

    def test_external_profile_never_gets_grammar(self):
        seen = {}

        def transport(profile, payload):
            seen.update(payload)
            return {"choices": [{"message": {"content": "hi"}}],
                    "usage": {"prompt_tokens": 1,
                              "completion_tokens": 1,
                              "total_tokens": 2}}

        request = self._request()
        request["disclosure_policy"] = "external_ok"
        result = self._router(transport, external=True).complete(request)
        self.assertNotIn("response_format", seen)
        self.assertIn("tools", seen)
        self.assertFalse(result["grammar_applied"])


class DirectedToolTurnTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_missing_evidence_directs_tool_turn(self):
        # Model finishes with an ungrounded claim first; the
        # claim check must direct a tool-only turn (finish
        # branch removed), then the model gathers evidence
        # and finishes grounded.
        with open(os.path.join(self.project, "note.txt"), "w") as fh:
            fh.write("code QK7-2094\n")
        provider = scripted_provider([
            {"content": "The code is QK7-2094."},
            tool_call("read_file", {"path": "note.txt"}, cid="c2"),
            {"content": "The code is QK7-2094."},
        ])
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "Report the code from the notes",
            project_path=self.project,
            criteria=[{"type": "text_contains", "text": "QK7-2094"}],
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        directed = [r for r in task_requests(provider)
                    if r.get("assisted_calls_only")]
        self.assertTrue(directed)
        schema = directed[0]["response_format"]["json_schema"]["schema"]
        self.assertEqual(schema.get("required"), ["calls"])
        self.assertNotIn("finish", schema.get("properties") or {})


class ProgressGuardHintTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_stagnation_directive_names_missing_file(self):
        provider = scripted_provider([
            tool_call("list_files", {"path": "."}),
            tool_call("list_files", {"path": "."}, cid="c2"),
            tool_call("list_files", {"path": "."}, cid="c3"),
            tool_call("write_file",
                      {"path": "calc.py",
                       "content": "print(1275)\n"}, cid="c4"),
            {"content": "calc.py created; it prints 1275."},
        ])
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "Create calc.py that prints 1275",
            project_path=self.project,
            criteria=[{"type": "file_contains", "path": "calc.py",
                       "text": "1275"}],
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        messages = self.store.get_job(job_id)["messages"]
        directives = [m["content"] for m in messages
                      if "[no progress]" in (m.get("content") or "")]
        self.assertTrue(directives)
        self.assertIn("calc.py", directives[0])


class SyntaxFeedbackTests(unittest.TestCase):
    def test_python_write_reports_syntax_error(self):
        from hub.engineering.tools import filesystem

        class Ctx:
            store = None
            job_id = "j"
            task_id = "t"
            step = 1

            def __init__(self, workspace):
                self.workspace = workspace

        with tempfile.TemporaryDirectory() as tmp:
            ctx = Ctx(tmp)
            bad = filesystem.write_file(
                ctx, {"path": "m.py", "content": "return * (\n"})
            self.assertFalse(bad["ok"])
            self.assertIn("syntax error", bad["syntax_error"])
            good = filesystem.write_file(
                ctx, {"path": "m.py",
                      "content": "def f():\n    return 1\n"})
            self.assertTrue(good["ok"])
            text = filesystem.write_file(
                ctx, {"path": "note.txt", "content": "return * (\n"})
            self.assertTrue(text["ok"])


class EditDisambiguationTests(unittest.TestCase):
    def test_ambiguous_edit_suggests_unique_context(self):
        from hub.engineering.tools import filesystem

        class Ctx:
            store = None
            job_id = "j"
            task_id = "t"
            step = 1

            def __init__(self, workspace):
                self.workspace = workspace

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "ops.py"), "w") as fh:
                fh.write("def add(a, b):\n    return a + b\n\n\n"
                         "def mul(a, b):\n    return a + b\n")
            ctx = Ctx(tmp)
            with self.assertRaises(ValueError) as caught:
                filesystem.edit_file(
                    ctx, {"path": "ops.py", "old_text": "return a + b",
                          "new_text": "return a * b"})
            message = str(caught.exception)
            self.assertIn("occurs 2 times", message)
            self.assertIn("def add(a, b):", message)


class CallTruncationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_over_cap_calls_truncated_not_terminal(self):
        with open(os.path.join(self.project, "a.txt"), "w") as fh:
            fh.write("hello\n")
        many = {"content": None, "tool_calls": [
            {"id": "c%d" % i, "type": "function",
             "function": {"name": "read_file",
                          "arguments": '{"path": "a.txt"}'}}
            for i in range(12)]}
        provider = scripted_provider([
            many, {"content": "a.txt says hello."}])
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "Read a.txt and report its content",
            project_path=self.project,
            criteria=[{"type": "text_contains", "text": "hello"}],
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("assisted_repair", kinds)


class VerificationFeedbackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_command_feedback_names_argv(self):
        provider = scripted_provider([
            {"content": "All done."},
            tool_call("write_file",
                      {"path": "marker.txt", "content": "x\n"},
                      cid="c2"),
            {"content": "marker.txt created."},
        ])
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "Create marker.txt",
            project_path=self.project,
            criteria=[{"type": "command_exit_zero",
                       "argv": ["sh", "-c", "test -f marker.txt"]}],
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        messages = self.store.get_job(job_id)["messages"]
        feedback = [m["content"] for m in messages
                    if "[verification failed]"
                    in (m.get("content") or "")]
        self.assertTrue(feedback)
        self.assertIn("test -f marker.txt", feedback[0])


class ApprovalUnavailableTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_approval_gated_tool_becomes_feedback(self):
        provider = scripted_provider([
            tool_call("web_research", {"query": "quokka"}),
            tool_call("write_file",
                      {"path": "out.txt", "content": "done\n"},
                      cid="c2"),
            {"content": "out.txt written."},
        ])
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "Write out.txt containing done",
            project_path=self.project,
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "done"}],
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("assisted_recovery", kinds)


class VerificationEvidenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_passed_grounds_on_verification_rows(self):
        provider = scripted_provider([
            tool_call("write_file",
                      {"path": "out.txt", "content": "ready\n"}),
            {"content": "out.txt written; verification passed."},
            {"content": "out.txt written; verification passed."},
        ])
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        job_id = runtime.create_job(
            "Write out.txt and confirm verification passed",
            project_path=self.project,
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "ready"},
                      {"type": "text_contains", "text": "passed"}],
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)


class NetworkGrantTests(unittest.TestCase):
    def test_allow_network_still_needs_fresh_approval(self):
        from hub.engineering import policy
        granted = policy.authorize(
            "fetch_url", {"url": "http://127.0.0.1:9/status"}, "job1",
            policy.CapabilityProfile(allow_network=True))
        self.assertFalse(granted.allowed)
        self.assertTrue(granted.needs_approval)
        ungranted = policy.authorize(
            "fetch_url", {"url": "http://127.0.0.1:9/status"}, "job1",
            policy.CapabilityProfile())
        self.assertTrue(ungranted.needs_approval)


class EvidenceWindowTests(unittest.TestCase):
    def test_long_json_line_yields_verbatim_window(self):
        blob = json.dumps({"tools": [
            {"name": "edit_file",
             "description": "replace one exact text block"},
            {"name": "patch_file",
             "description": "apply a unified diff"}]})
        evidence = [("tool_discovery", blob, {})]
        line = assisted.evidence_line_for("exact", evidence)
        self.assertIn("exact", line)
        self.assertLessEqual(len(line), 220)
        composed = assisted.compose_grounded_finish(
            [{"type": "text_contains", "text": "exact"},
             {"type": "text_contains", "text": "diff"}],
            evidence, [])
        self.assertIn("exact", composed)
        self.assertIn("diff", composed)


class AssistedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def _write(self, rel, text):
        path = os.path.join(self.project, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _runtime(self, responses):
        provider = scripted_provider(responses)
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=provider)
        return runtime, provider

    def _job(self, runtime, goal, criteria, assisted_mode=True):
        return runtime.create_job(
            goal, project_path=self.project, criteria=criteria,
            plan_with_provider=False, assisted_mode=assisted_mode)

    def _event_kinds(self, job_id):
        return [e["kind"] for e in self.store.list_events(job_id)]

    def test_early_exit_finishes_without_wandering(self):
        # The T01 failure shape: correct first call, then the
        # model would wander. Early exit must finish after the
        # first group with no second model call.
        runtime, provider = self._runtime([
            tool_call("write_file",
                      {"path": "result.txt", "content": "done\n"}),
            tool_call("search_code", {"pattern": "zzz"}, cid="c2"),
            {"content": "wandering summary"},
        ])
        job_id = self._job(
            runtime, "Write result.txt containing the word done",
            [{"type": "file_contains", "path": "result.txt",
              "text": "done"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertEqual(len(task_requests(provider)), 1)
        self.assertIn("assisted_early_exit", self._event_kinds(job_id))

    def test_early_exit_text_criteria_directive_then_claim(self):
        self._write("data.txt", "the magic word is alpha\n")
        # The router pre-reads the named file; the model only
        # states the grounded answer after the finish directive.
        runtime, provider = self._runtime([
            {"content": "The magic word is alpha."},
        ])
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        # Router pre-read + directive: the model only finishes.
        self.assertEqual(len(task_requests(provider)), 1)
        kinds = self._event_kinds(job_id)
        self.assertIn("assisted_deterministic_step", kinds)
        self.assertIn("assisted_early_exit", kinds)
        evidence = self.store.list_evidence(job_id)
        self.assertTrue(any(e["kind"] == "assisted:tool_evidence"
                            for e in evidence))

    def test_provider_loading_503_waits_without_burning_retries(self):
        # Local servers answer 503 "Loading model" while weights
        # load. The runtime must wait out readiness instead of
        # exhausting the retry budget against a server that
        # cannot answer yet (live: patched-LoRA T04).
        self._write("data.txt", "the magic word is alpha\n")
        attempts = {"n": 0}

        def loading_provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2},
                        "provider": "mock", "model": "mock-1"}
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise RuntimeError(
                    'provider HTTP 503: {"error":{"message":'
                    '"Loading model","type":"unavailable_error",'
                    '"code":503}}')
            return {"message": {"content": "The magic word is alpha."},
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1"}
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=loading_provider)
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}],
            assisted_mode=True)
        import hub.engineering.runtime as runtime_mod
        with unittest.mock.patch.object(
                runtime_mod.time, "sleep", lambda s: None):
            job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        waits = [e for e in self.store.list_events(job_id)
                 if e["kind"] == "assisted_transport_backoff"
                 and (e.get("data") or {}).get("kind") == "loading_wait"]
        self.assertEqual(len(waits), 2)

    def test_transport_death_waits_without_burning_retries(self):
        # A local server dying mid-job (URLError) and being
        # restarted by its supervisor is readiness, not a model
        # failure: assisted mode waits without burning the
        # retry budget (live: patched-LoRA T05).
        self._write("data.txt", "the magic word is alpha\n")
        attempts = {"n": 0}

        def dying_provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2},
                        "provider": "mock", "model": "mock-1"}
            attempts["n"] += 1
            if attempts["n"] <= 3:
                raise RuntimeError(
                    "provider request failed: URLError")
            return {"message": {"content": "The magic word is alpha."},
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1"}
        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=dying_provider)
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}],
            assisted_mode=True)
        import hub.engineering.runtime as runtime_mod
        with unittest.mock.patch.object(
                runtime_mod.time, "sleep", lambda s: None):
            job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        waits = [e for e in self.store.list_events(job_id)
                 if e["kind"] == "assisted_transport_backoff"
                 and (e.get("data") or {}).get("kind")
                 == "transport_wait"]
        self.assertEqual(len(waits), 3)

    def test_unavailable_capability_degrades_not_fails_job(self):
        # A prerequisite capability that cannot be provisioned
        # (host installs disabled by policy) degrades the
        # toolset; the mission still runs and its criteria
        # decide the outcome (live: patched-LoRA T02).
        runtime, provider = self._runtime([
            tool_call("write_file",
                      {"path": "out.txt", "content": "hi\n"}),
            {"content": "wrote out.txt"},
        ])

        def denied(self_rt, job_id, task, name, profile, workspace,
                   step=0, operator_initiated=False):
            return {"status": "failed",
                    "detail": "host installation not enabled by "
                              "operator (allow_install profile flag)",
                    "approval": None}
        from hub.engineering import capabilities as cap_mod
        real_detect = cap_mod.detect

        def missing_python(name, workspace=None, path_dirs=(),
                           run=None):
            if name == "python":
                return {"name": name, "present": False, "path": "",
                        "version": "", "source": "missing",
                        "detail": "patched missing"}
            return real_detect(name, workspace=workspace,
                               path_dirs=path_dirs, run=run)
        with unittest.mock.patch.object(
                Runtime, "_ensure_capability_runtime", denied), \
                unittest.mock.patch.object(
                    cap_mod, "detect", missing_python):
            job_id = self._job(
                runtime,
                "Write out.txt containing hi with a python script",
                [{"type": "file_contains", "path": "out.txt",
                  "text": "hi"}])
            job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        kinds = self._event_kinds(job_id)
        self.assertIn("capability_unavailable", kinds)
        ensure = [t for t in self.store.list_tasks(job_id)
                  if t.get("kind") == "ensure_capability"]
        self.assertTrue(ensure)
        self.assertEqual(ensure[0]["status"], "reported")

    def test_workspace_copy_keeps_project_data_dir(self):
        # prepare_workspace must not drop a project's data/
        # directory: jobs asked to read data files need them
        # (live: patched-LoRA T04 lost data/tides.csv).
        from hub.engineering import executor
        self._write("data/tides.csv", "time,height\n00:00,4.7\n")
        self._write("models/weights.gguf", "not copied")
        job_id = self.store.create_job("copy test")
        workspace, method = executor.prepare_workspace(
            self.store, job_id, project_path=self.project)
        self.assertTrue(os.path.isfile(
            os.path.join(workspace, "data", "tides.csv")))
        self.assertFalse(os.path.exists(
            os.path.join(workspace, "models", "weights.gguf")))

    def test_degenerate_streak_relaxes_grammar(self):
        # Grammar turns collapsing to empty output twice relax
        # the grammar: the next turn runs unconstrained and the
        # repair layer validates native tool calls (live:
        # patched-LoRA T06).
        runtime, provider = self._runtime([
            {"content": "{\n\n }"},
            {"content": "{}"},
            tool_call("write_file",
                      {"path": "a.txt", "content": "done\n"},
                      cid="c3"),
            tool_call("write_file",
                      {"path": "b.txt", "content": "done\n"},
                      cid="c4"),
            {"content": "wrote both files"},
        ])
        job_id = self._job(
            runtime,
            "Write a.txt and b.txt each containing the word done",
            [{"type": "file_contains", "path": "a.txt",
              "text": "done"},
             {"type": "file_contains", "path": "b.txt",
              "text": "done"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        relaxed = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"
                   and (e.get("data") or {}).get("kind")
                   == "grammar_relaxed"]
        self.assertEqual(len(relaxed), 1)
        requests = task_requests(provider)
        self.assertTrue(requests[0].get("response_format"))
        self.assertFalse(requests[2].get("response_format"))
        # Relaxation latches for the rest of the task: the
        # productive relaxed turn does not re-arm the grammar.
        self.assertFalse(requests[3].get("response_format"))

    def test_isolation_unavailable_retries_once(self):
        # A sandbox backend that fails to start is transient
        # infrastructure: assisted mode retries the idempotent
        # call once after a delay (live: patched-LoRA T06
        # run_tests).
        import hub.engineering.runtime as runtime_mod
        runtime, provider = self._runtime([
            tool_call("run_tests", {}),
            tool_call("write_file",
                      {"path": "result.txt", "content": "done\n"},
                      cid="c2"),
            {"content": "tests pass; wrote result.txt"},
        ])
        calls = {"n": 0}
        real_execute = runtime_mod._tools.execute_tool

        def flaky_execute(ctx, name, args):
            if name == "run_tests":
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"ok": False,
                            "error": "isolation unavailable: qemu "
                                     "guest failed: boot timeout"}
                return {"ok": True, "exit_code": 0,
                        "stdout": "all tests passed"}
            return real_execute(ctx, name, args)
        job_id = self._job(
            runtime,
            "Write result.txt containing the word done",
            [{"type": "file_contains", "path": "result.txt",
              "text": "done"}])
        with unittest.mock.patch.object(
                runtime_mod._tools, "execute_tool",
                flaky_execute), \
                unittest.mock.patch.object(
                    runtime_mod.time, "sleep", lambda s: None):
            job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertEqual(calls["n"], 2)
        retries = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_recovery"
                   and (e.get("data") or {}).get("kind")
                   == "isolation_retry"]
        self.assertEqual(len(retries), 1)

    def test_git_project_workspace_is_self_contained_repo(self):
        # A linked worktree's .git file points at a host
        # absolute gitdir that sandboxed execution cannot
        # reach, and the git tools' isdir check rejected it:
        # git inspection failed with "not a git repository"
        # (live: patched-LoRA T10). Small repos copy .git in.
        import subprocess
        from hub.engineering import executor
        from hub.engineering.tools import git as git_tools
        from hub.engineering.tools import ToolContext
        env = dict(os.environ)
        subprocess.run(["git", "init", "-q"], cwd=self.project,
                       check=True, env=env)
        subprocess.run(["git", "config", "user.email", "t@t"],
                       cwd=self.project, check=True)
        subprocess.run(["git", "config", "user.name", "t"],
                       cwd=self.project, check=True)
        self._write("app.py", "x = 1\n")
        subprocess.run(["git", "add", "-A"], cwd=self.project,
                       check=True)
        subprocess.run(["git", "commit", "-qm", "initial"],
                       cwd=self.project, check=True)
        self._write("app.py", "x = 2\n")
        job_id = self.store.create_job("git workspace test")
        workspace, method = executor.prepare_workspace(
            self.store, job_id, project_path=self.project)
        self.assertEqual(method, "copy_git")
        self.assertTrue(os.path.isdir(
            os.path.join(workspace, ".git")))
        ctx = ToolContext(workspace, store=self.store,
                          job_id=job_id, task_id="", step=0,
                          data_dir=self.data_dir)
        status = git_tools.git_status(ctx, {})
        self.assertTrue(status["ok"], status)
        self.assertIn("app.py", status["stdout"])

    def test_budget_exhaustion_finishes_from_evidence(self):
        # When the budget runs out after the work is done but
        # before the finish prose lands, assisted mode finishes
        # from verified evidence instead of discarding the
        # completion (live: patched-LoRA T11).
        self._write("data.txt", "the magic word is alpha\n")
        runtime, provider = self._runtime([
            tool_call("write_file",
                      {"path": "result.txt", "content": "done\n"}),
            {"content": "The magic word is alpha."},
        ])
        job_id = runtime.create_job(
            "Read data.txt, write result.txt containing done, "
            "and report the magic word",
            project_path=self.project,
            criteria=[{"type": "file_contains",
                       "path": "result.txt", "text": "done"},
                      {"type": "text_contains", "text": "alpha"}],
            budgets={"max_calls": 1, "max_input_tokens": 100000,
                     "max_output_tokens": 10000,
                     "max_seconds": 3600,
                     "max_tool_executions": 40, "max_retries": 2,
                     "max_concurrent_workers": 1},
            plan_with_provider=False, assisted_mode=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        finishes = [e for e in self.store.list_events(job_id)
                    if e["kind"] == "assisted_early_exit"
                    and (e.get("data") or {}).get("mode")
                    == "evidence_finish"]
        self.assertTrue(finishes)

    def test_context_reset_after_repair_exhaustion(self):
        # Repair burn is invisible to the progress guard (it
        # only sees executed tool groups), and a job retry
        # replays the same polluted context. Exhausting the
        # repair budget earns one compact-context reset: the
        # degenerate turns are discarded, the unmet criteria
        # and gathered evidence are carried, and the model
        # starts aimed (live: patched-LoRA T06 burned 11
        # repairs across attempts without an edit).
        runtime, provider = self._runtime([
            {"content": "{}"},
            {"content": "{}"},
            {"content": "{}"},
            tool_call("write_file",
                      {"path": "result.txt", "content": "done\n"},
                      cid="c4"),
            {"content": "wrote result.txt"},
        ])
        job_id = self._job(
            runtime, "Write result.txt containing the word done",
            [{"type": "file_contains", "path": "result.txt",
              "text": "done"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        resets = [e for e in self.store.list_events(job_id)
                  if e["kind"] == "assisted_recovery"
                  and (e.get("data") or {}).get("kind")
                  == "context_reset"]
        self.assertEqual(len(resets), 1)
        reset_requests = [
            r for r in task_requests(provider)
            if any("[context reset]" in str(m.get("content") or "")
                   for m in r.get("messages") or [])]
        self.assertTrue(reset_requests)
        digest_text = " ".join(
            str(m.get("content") or "")
            for m in reset_requests[0]["messages"])
        self.assertIn("result.txt", digest_text)
        self.assertIn("Unmet criteria", digest_text)

    def test_context_reset_only_once(self):
        # A second repair exhaustion after the reset fails
        # honestly: the reset is one recovery per task, not a
        # loop.
        runtime, provider = self._runtime(
            [{"content": "{}"}] * 20)
        job_id = self._job(
            runtime, "Write result.txt containing the word done",
            [{"type": "file_contains", "path": "result.txt",
              "text": "done"}])
        job = runtime.run_job(job_id)
        self.assertNotEqual(job["status"], "verified_complete")
        resets = [e for e in self.store.list_events(job_id)
                  if e["kind"] == "assisted_recovery"
                  and (e.get("data") or {}).get("kind")
                  == "context_reset"]
        self.assertEqual(len(resets), 1)

    def test_reset_digest_names_pending_and_truncates(self):
        digest = assisted.reset_digest(
            "Fix the pricing bug",
            [{"type": "tests_pass"}],
            [{"type": "file_contains", "path": "app/pricing.py",
              "text": "- discount"}],
            [("run_tests", "x" * 900, {})])
        self.assertIn("app/pricing.py", digest)
        self.assertIn("run_tests", digest)
        self.assertLess(len(digest), 1200)

    def test_degenerate_finish_turn_reprompts_and_recovers(self):
        # Live failure shape (patched-LoRA T01): after the finish
        # directive the grammar turn collapsed to braces +
        # whitespace, burning claim attempts. The directed turn
        # must be finish-only constrained, the degenerate output
        # reprompted as a format failure, and the retry finish.
        self._write("data.txt", "the magic word is alpha\n")
        runtime, provider = self._runtime([
            {"content": "{\n\n\n \t\t\t\t    \t\t\t\t       }"},
            {"content": "The magic word is alpha."},
        ])
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        requests = task_requests(provider)
        self.assertTrue(requests[0].get("assisted_finish_only"))
        self.assertEqual(
            requests[0]["response_format"]["json_schema"]["name"],
            "assisted_finish")
        self.assertEqual(requests[0]["max_tokens"],
                         assisted.FINISH_MAX_TOKENS)
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(e["data"].get("reason")
                            == "degenerate_turn" for e in repairs))
        # The degenerate turn must not consume claim attempts.
        self.assertNotIn("assisted_claim_check",
                         self._event_kinds(job_id))

    def test_finish_summary_marker_stripped(self):
        # Live probe: finish summary carried a leaked marker
        # ("The checksum is </tool_call>."). Format repair strips
        # it before the claim check, journaled.
        self._write("data.txt", "the magic word is alpha\n")
        runtime, provider = self._runtime([
            {"content": '{"finish": "The magic word is '
                        'alpha</tool_call>."}'},
        ])
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertNotIn("<tool_call>", job["report"] or "")
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(
            e["data"].get("kind") == "marker_strip"
            and e["data"].get("tool") == "finish" for e in repairs))

    def test_transport_backoff_then_recovery(self):
        # Local server dies/restarts under box pressure: assisted
        # jobs back off instead of burning the retry budget
        # against a dead port.
        from unittest import mock
        self._write("data.txt", "the magic word is alpha\n")
        calls = {"n": 0}

        def flaky(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2},
                        "provider": "mock", "model": "mock-1",
                        "routing_reason": "test planner"}
            calls["n"] += 1
            if calls["n"] <= 2:
                raise router_mod.ProviderError(
                    "provider request failed: URLError")
            return {"message": {"content":
                                "The magic word is alpha."},
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5,
                              "total_tokens": 15},
                    "provider": "mock", "model": "mock-1",
                    "routing_reason": "test provider"}

        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=flaky)
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        with mock.patch("hub.engineering.runtime.time.sleep") \
                as slept:
            job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        backoffs = [c.args[0] for c in slept.call_args_list
                    if c.args and isinstance(c.args[0], (int, float))
                    and c.args[0] >= 10]
        self.assertEqual(backoffs, [45, 135])
        self.assertIn("assisted_transport_backoff",
                      self._event_kinds(job_id))

    def test_empty_finish_summary_reprompts(self):
        self._write("data.txt", "the magic word is alpha\n")
        runtime, provider = self._runtime([
            {"content": '{"finish": "   "}'},
            {"content": '{"finish": "The magic word is alpha."}'},
        ])
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(e["data"].get("reason")
                            == "degenerate_turn" for e in repairs))

    def test_evidence_finish_when_model_never_states_value(self):
        # Live T01 shape, second half: criteria verified from
        # evidence, but every finish turn omits the grounded
        # value. After directives/claim attempts are spent the
        # system composes the finish from the evidence line
        # instead of discarding a verified completion.
        self._write("data.txt", "the magic word is alpha\n")
        runtime, provider = self._runtime([
            {"content": '{"finish": "I read the file."}'},
        ])
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertIn("alpha", job["report"])
        self.assertIn("magic word is alpha", job["report"])
        finishes = [e for e in self.store.list_events(job_id)
                    if e["kind"] == "assisted_early_exit"
                    and e["data"].get("mode") == "evidence_finish"]
        self.assertTrue(finishes)

    def test_evidence_finish_when_provider_dies_at_finish(self):
        # Live T01 shape, fatal half: evidence gathered and
        # criteria verified, then the provider dies (local
        # server lost) and retries exhaust. The verified
        # completion finishes from evidence, not budget_exhausted.
        self._write("data.txt", "the magic word is alpha\n")

        def dying_provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2},
                        "provider": "mock", "model": "mock-1",
                        "routing_reason": "test planner"}
            raise OSError("connection refused")

        runtime = Runtime(self.store, data_dir=self.data_dir,
                          provider=dying_provider)
        job_id = self._job(
            runtime, "Read data.txt and report the magic word",
            [{"type": "text_contains", "text": "alpha"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertIn("magic word is alpha", job["report"])
        kinds = self._event_kinds(job_id)
        self.assertIn("provider_error", kinds)
        finishes = [e for e in self.store.list_events(job_id)
                    if e["kind"] == "assisted_early_exit"
                    and e["data"].get("mode") == "evidence_finish"]
        self.assertTrue(finishes)

    def test_evidence_finish_never_fabricates(self):
        # No grounding evidence line -> no composed finish.
        claim = assisted.compose_grounded_finish(
            [{"type": "text_contains", "text": "alpha"}],
            [("read_file", "nothing relevant here\n", {})],
            [{"criterion": {"type": "text_contains",
                            "text": "alpha"},
              "detail": "matching evidence row x"}])
        self.assertEqual(claim, "")

    def test_deterministic_arithmetic_zero_model_steps(self):
        runtime, provider = self._runtime([
            {"content": "17 + 25 = 42"},
        ])
        job_id = self._job(
            runtime, "What is 17 + 25?",
            [{"type": "text_contains", "text": "42"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        # Deterministic attribution: the event names the step's
        # tools; the journal shows the execution.
        events = [e for e in self.store.list_events(job_id)
                  if e["kind"] == "assisted_deterministic_step"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"]["tools"], ["run_python"])
        journal = self.store.journal_list(job_id)
        self.assertEqual([r["tool"] for r in journal], ["run_python"])
        self.assertEqual(len(task_requests(provider)), 1)

    def test_judgment_objective_gets_no_router_step(self):
        runtime, provider = self._runtime([
            {"content": "Refactor complete."},
        ])
        job_id = self._job(
            runtime, "Refactor the parser to be cleaner",
            [{"type": "manual"}])
        runtime.run_job(job_id)
        self.assertNotIn("assisted_deterministic_step",
                         self._event_kinds(job_id))

    def test_router_csv_aggregate(self):
        self._write("sales.csv", "item,amount\napples,10\npears,42\n")
        runtime, provider = self._runtime([
            {"content": "The highest amount is 42."},
        ])
        job_id = self._job(
            runtime,
            "Read sales.csv and tell me the highest value in "
            "the amount column",
            [{"type": "text_contains", "text": "42"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        events = [e for e in self.store.list_events(job_id)
                  if e["kind"] == "assisted_deterministic_step"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"]["tools"],
                         ["read_document", "run_python"])

    def test_recovery_read_miss_lists_parent(self):
        self._write("settings.txt", "mode = beta\n")
        runtime, provider = self._runtime([
            tool_call("read_file", {"path": "settings.txt"}),
            {"content": "The mode is beta."},
        ])
        job_id = self._job(
            runtime, "Read config.txt and report the mode",
            [{"type": "text_contains", "text": "beta"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertIn("assisted_recovery", self._event_kinds(job_id))

    def test_repair_wrapperless_json_extracted(self):
        self._write("data.txt", "gamma value\n")
        runtime, provider = self._runtime([
            {"content": 'Let me look. {"tool": "read_file", '
                        '"arguments": {"path": "data.txt"}}'},
            {"content": "The value is gamma."},
        ])
        job_id = self._job(
            runtime, "Report the value in the workspace",
            [{"type": "text_contains", "text": "gamma"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(e["data"].get("kind") == "extraction"
                            for e in repairs))

    def test_repair_wrong_arg_name(self):
        self._write("data.txt", "delta value\n")
        runtime, provider = self._runtime([
            tool_call("read_file", {"file": "data.txt"}),
            {"content": "The value is delta."},
        ])
        job_id = self._job(
            runtime, "Report the value in the workspace",
            [{"type": "text_contains", "text": "delta"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(e["data"].get("kind") == "arg_repair"
                            for e in repairs))

    def test_marker_in_arg_stripped_before_execution(self):
        # Schema-valid but corrupted: the pattern carries a leaked
        # harness marker. Unstripped, the search finds nothing and
        # the claim cannot ground; stripped, it verifies.
        self._write("code.py", "def quokka():\n    return 1\n")
        runtime, provider = self._runtime([
            tool_call("search_code",
                      {"pattern": "def quokka<tool_call>"}),
            {"content": "Found def quokka in code.py."},
        ])
        job_id = self._job(
            runtime, "Report the workspace contents",
            [{"type": "text_contains", "text": "quokka"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(e["data"].get("kind") == "marker_strip"
                            for e in repairs))
        journal = self.store.journal_list(job_id)
        searched = [r for r in journal
                    if r.get("tool") == "search_code"]
        self.assertTrue(searched)
        self.assertNotIn("<tool_call>",
                         searched[0].get("args_json") or "")

    def test_repair_unrepairable_reprompts_with_exact_error(self):
        self._write("a.txt", "one\n")
        self._write("b.txt", "two\n")
        runtime, provider = self._runtime([
            tool_call("read_file", {}),
            tool_call("read_file", {"path": "a.txt"}, cid="c2"),
            {"content": "The file says one."},
        ])
        job_id = self._job(
            runtime, "Report the workspace contents",
            [{"type": "text_contains", "text": "one"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        requests = task_requests(provider)
        feedback = " ".join(
            str(m.get("content") or "")
            for m in requests[1]["messages"])
        self.assertIn("missing required argument: path", feedback)

    def test_narrated_intent_reprompts(self):
        self._write("data.txt", "epsilon value\n")
        runtime, provider = self._runtime([
            {"content": "I will now read the file to check it."},
            tool_call("read_file", {"path": "data.txt"}, cid="c2"),
            {"content": "The value is epsilon."},
        ])
        job_id = self._job(
            runtime, "Report the value in the workspace",
            [{"type": "text_contains", "text": "epsilon"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        repairs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "assisted_repair"]
        self.assertTrue(any(e["data"].get("reason") == "narrated_intent"
                            for e in repairs))

    def test_claim_check_feedback_then_pass(self):
        self._write("data.txt", "zeta value\n")
        runtime, provider = self._runtime([
            tool_call("read_file", {"path": "data.txt"}),
            {"content": "All done."},
            {"content": "The value is zeta."},
        ])
        job_id = self._job(
            runtime, "Report the value in the workspace",
            [{"type": "text_contains", "text": "zeta"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        self.assertIn("assisted_claim_check", self._event_kinds(job_id))
        requests = task_requests(provider)
        feedback = " ".join(
            str(m.get("content") or "")
            for m in requests[2]["messages"])
        self.assertIn("zeta", feedback)

    def test_progress_guard_directive_then_pause(self):
        self._write("a.txt", "content\n")
        runtime, provider = self._runtime([
            tool_call("search_code", {"pattern": "never-present"}),
        ])
        job_id = self._job(
            runtime, "Improve the workspace somehow",
            [{"type": "file_contains", "path": "a.txt",
              "text": "impossible"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "paused", job)
        kinds = self._event_kinds(job_id)
        self.assertIn("assisted_progress_guard", kinds)
        self.assertLessEqual(len(task_requests(provider)), 6)

    def test_delegate_child_shares_parent_workspace(self):
        self._write("child.txt", "child token: beta\n")
        runtime, provider = self._runtime([
            tool_call("delegate_task", {
                "goal": "Read child.txt and report the token",
                "criteria": [{"type": "text_contains",
                              "text": "beta"}]}),
            tool_call("read_file", {"path": "child.txt"}, cid="c2"),
            {"content": "The child token is beta."},
            {"content": "Sub-task confirmed beta."},
        ])
        job_id = self._job(
            runtime, "Use a sub-task to read child.txt",
            [{"type": "text_contains", "text": "beta"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        delegated = [e for e in self.store.list_events(job_id)
                     if e["kind"] == "delegated"]
        self.assertEqual(len(delegated), 1)
        child = self.store.get_job(delegated[0]["data"]["child_job_id"])
        self.assertEqual(child["status"], "verified_complete")
        self.assertEqual(child["workspace"], job["workspace"])
        self.assertTrue(child["config"].get("assisted_mode"))

    def test_flag_off_no_assisted_behavior(self):
        runtime, provider = self._runtime([
            tool_call("write_file",
                      {"path": "result.txt", "content": "done\n"}),
            {"content": "Wrote result.txt with done."},
        ])
        job_id = self._job(
            runtime, "Write result.txt containing the word done",
            [{"type": "file_contains", "path": "result.txt",
              "text": "done"}], assisted_mode=False)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete", job)
        # No early exit: the model was asked to finish itself.
        self.assertEqual(len(task_requests(provider)), 2)
        kinds = self._event_kinds(job_id)
        self.assertFalse(any(k.startswith("assisted_") for k in kinds))
        for request in task_requests(provider):
            self.assertNotIn("assisted_mode", request)
            self.assertNotIn("response_format", request)
        self.assertFalse(job["config"].get("assisted_mode"))

    def test_flag_default_off_and_env_default(self):
        runtime, _provider = self._runtime([{"content": "x"}])
        job_id = runtime.create_job("goal", project_path=self.project,
                                    criteria=[], plan_with_provider=False)
        job = self.store.get_job(job_id)
        self.assertFalse(job["config"]["assisted_mode"])
        self.assertFalse(assisted.enabled_for(job))
        self.assertTrue(assisted.env_default_enabled(
            {"CETI_ASSISTED_MODE": "1"}))
        self.assertFalse(assisted.env_default_enabled({}))


if __name__ == "__main__":
    unittest.main()
