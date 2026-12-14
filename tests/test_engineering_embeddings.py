"""Embedding assist: client fail-soft, tool gating, verified-example
retrieval, semantic code merge, runtime wiring, flag-off identity."""
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import context, embeddings, tools
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store


class FakeEmbedder(embeddings.EmbeddingClient):
    """Deterministic bag-of-words embedder for tests.

    Cosine similarity tracks word overlap, which is enough to
    exercise gating/retrieval mechanics without a server. An
    optional synonym map lets one test exercise meaning-based
    recall the lexical scorer cannot see.
    """

    def __init__(self, dims=128, synonyms=None, down=False):
        super().__init__(endpoint="fake://embed", timeout=1,
                         cooldown_s=60)
        self.dims = dims
        self.synonyms = synonyms or {}
        self.down = down
        self.embed_calls = 0

    def _vec(self, text):
        vec = [0.0] * self.dims
        for word in re.findall(r"[a-z0-9]+", str(text).lower()):
            word = self.synonyms.get(word, word)
            bucket = int(hashlib.md5(word.encode()).hexdigest(), 16) \
                % self.dims
            vec[bucket] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed(self, texts):
        self.embed_calls += 1
        if self.down:
            self.failures += 1
            self._down_until = 1e18
            return None
        import time
        self._last_ok_at = time.time()
        return [self._vec(t) for t in texts]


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


class VectorMathTests(unittest.TestCase):
    def test_pack_unpack_roundtrip(self):
        vec = [0.1, -0.5, 3.25, 0.0]
        back = embeddings.unpack_vector(
            embeddings.pack_vector(vec), len(vec))
        self.assertEqual(len(back), 4)
        for a, b in zip(vec, back):
            self.assertAlmostEqual(a, b, places=5)

    def test_cosine(self):
        self.assertAlmostEqual(
            embeddings.cosine([1.0, 0.0], [1.0, 0.0]), 1.0)
        self.assertAlmostEqual(
            embeddings.cosine([1.0, 0.0], [0.0, 1.0]), 0.0)
        self.assertEqual(embeddings.cosine([], [1.0]), 0.0)
        self.assertEqual(embeddings.cosine([0.0], [1.0]), 0.0)


class ClientTests(unittest.TestCase):
    def test_dead_server_fails_soft_with_cooldown(self):
        client = embeddings.EmbeddingClient(
            endpoint="http://127.0.0.1:9/v1/embeddings", timeout=2,
            cooldown_s=60)
        self.assertIsNone(client.embed(["hello"]))
        self.assertEqual(client.state(), "down")
        self.assertEqual(client.failures, 1)
        # Cooldown: second call does not re-attempt.
        self.assertIsNone(client.embed(["hello"]))
        self.assertEqual(client.failures, 1)
        self.assertIsNone(client.embed_one("hello"))


class StoreEmbeddingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)

    def test_roundtrip(self):
        vec = [0.5, 0.5]
        self.store.upsert_embedding(
            "tool", "read_file", "h1", embeddings.pack_vector(vec),
            embeddings.vector_norm(vec), 2, meta={"x": 1})
        row = self.store.get_embedding("tool", "read_file")
        self.assertEqual(row["text_hash"], "h1")
        self.assertEqual(row["meta"], {"x": 1})
        self.assertEqual(self.store.count_embeddings("tool"), 1)
        self.store.upsert_embedding(
            "tool", "read_file", "h2", embeddings.pack_vector(vec),
            1.0, 2)
        self.assertEqual(self.store.count_embeddings("tool"), 1)
        self.assertEqual(
            self.store.get_embedding("tool", "read_file")["text_hash"],
            "h2")
        self.store.delete_embeddings("tool")
        self.assertEqual(self.store.count_embeddings("tool"), 0)
        self.assertIsNone(self.store.get_embedding("tool", "read_file"))


class GatingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.fake = FakeEmbedder()
        self.engine = embeddings.AssistEngine(self.store,
                                              client=self.fake)

    def test_relevant_tools_presented_core_always(self):
        gated = self.engine.gate_tools(
            "run the test suite and fix the failing test",
            top_k=8)
        self.assertIsNotNone(gated)
        presented = gated["presented"]
        self.assertIn("run_tests", presented)
        self.assertIn("edit_file", presented)  # core edit path
        for core in embeddings.CORE_TOOLS:
            self.assertIn(core, presented)
        self.assertIn("adb_audit", gated["gated_out"])
        self.assertLess(len(presented), len(tools.REGISTRY))
        # Schemas are the real registry schemas for presented tools.
        names = [s["function"]["name"] for s in gated["schemas"]]
        self.assertEqual(names, presented)

    def test_used_tools_never_gated_out(self):
        gated = self.engine.gate_tools(
            "write a poem about the sea", top_k=3,
            used_tools=["adb_audit"])
        self.assertIn("adb_audit", gated["presented"])

    def test_schema_hash_cache_and_reembed(self):
        self.assertTrue(self.engine.ensure_tool_embeddings())
        calls_after_first = self.fake.embed_calls
        # Fresh engine, same store: cache hits, no embed calls.
        engine2 = embeddings.AssistEngine(self.store,
                                          client=self.fake)
        self.assertTrue(engine2.ensure_tool_embeddings())
        self.assertEqual(self.fake.embed_calls, calls_after_first)
        # Corrupt one stored hash: exactly that tool re-embeds.
        row = self.store.get_embedding("tool", "read_file")
        self.store.upsert_embedding(
            "tool", "read_file", "stale", row["vector"], row["norm"],
            row["dims"])
        engine3 = embeddings.AssistEngine(self.store,
                                          client=self.fake)
        self.assertTrue(engine3.ensure_tool_embeddings())
        self.assertEqual(self.fake.embed_calls, calls_after_first + 1)
        self.assertNotEqual(
            self.store.get_embedding("tool", "read_file")["text_hash"],
            "stale")

    def test_down_server_gating_fails_soft(self):
        engine = embeddings.AssistEngine(
            self.store, client=FakeEmbedder(down=True))
        self.assertIsNone(engine.gate_tools("anything"))
        text, meta = engine.retrieve_guidance("anything")
        self.assertEqual(text, "")
        self.assertEqual(meta["server"], "down")

    def test_capability_gating(self):
        kept, dropped = self.engine.gate_capabilities(
            "connect to the android device with adb",
            ["adb", "dtc", "node"],
            {"adb": "android debug bridge for devices",
             "dtc": "device tree compiler for kernels",
             "node": "javascript runtime"})
        self.assertIn("adb", kept)
        self.assertIn("node", dropped)


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.engine = embeddings.AssistEngine(
            self.store, client=FakeEmbedder())

    def _seed_procedure(self, title, tool_names):
        steps = [{"tool": t, "args_hash": "a", "result_hash": "r"}
                 for t in tool_names]
        pid = self.store.add_procedure(title, steps, job_id="seed")
        self.engine.record_procedure(
            {"id": pid, "title": title, "steps": steps,
             "job_id": "seed", "task_id": ""})
        return pid

    def test_similar_example_retrieved_dissimilar_not(self):
        self._seed_procedure(
            "Fix the failing inventory test",
            ["read_file", "edit_file", "run_tests"])
        self._seed_procedure(
            "Audit the tablet over ADB", ["adb_audit"])
        text, meta = self.engine.retrieve_guidance(
            "Fix the failing test in the inventory module")
        self.assertIn("Fix the failing inventory test", text)
        self.assertIn("read_file -> edit_file -> run_tests", text)
        self.assertNotIn("Audit the tablet", text)
        self.assertEqual(meta["examples"], 1)
        self.assertIn("guidance only", text)

    def test_failure_caution_labelled(self):
        self.engine.record_failure_record(
            "Rename the timeout config key",
            "verification failed: contains:config.json:deadline",
            ["edit_file", "run_tests"], job_id="seed",
            task_id="f1")
        text, meta = self.engine.retrieve_guidance(
            "Rename the timeout key in the config file")
        self.assertTrue(meta["caution"])
        self.assertIn("[embedding-assist caution]", text)
        self.assertIn("Rename the timeout config key", text)

    def test_guidance_budget_cap(self):
        for i in range(6):
            self._seed_procedure(
                "Fix the failing inventory test variant %d %s"
                % (i, "x" * 200),
                ["read_file", "edit_file", "run_tests"])
        text, _meta = self.engine.retrieve_guidance(
            "Fix the failing inventory test", n=6, char_cap=400)
        self.assertLessEqual(len(text), 400)

    def test_backfill_embeds_existing_procedures(self):
        self.store.add_procedure(
            "Write the release notes file",
            [{"tool": "write_file", "args_hash": "a",
              "result_hash": "r"}], job_id="seed")
        counts = self.engine.backfill()
        self.assertEqual(counts["procedures"], 1)
        self.assertEqual(self.store.count_embeddings("procedure"), 1)
        counts2 = self.engine.backfill()
        self.assertEqual(counts2["procedures"], 0)


class SemanticRetrievalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(self.ws)
        with open(os.path.join(self.ws, "ping.py"), "w") as f:
            f.write("def quokka_ping():\n    return 'pong'\n")
        with open(os.path.join(self.ws, "books.py"), "w") as f:
            f.write("# reconcile the books for each customer\n"
                    "def reconcile_books(rows):\n"
                    "    return sum(rows)\n")
        # Synonyms let the fake embedder see meaning the lexical
        # scorer cannot (the real EmbeddingGemma does this).
        self.fake = FakeEmbedder(synonyms={
            "reconciliation": "reconcile", "balance": "books",
            "account": "customer"})
        self.engine = embeddings.AssistEngine(self.store,
                                              client=self.fake)
        context.build_code_index(self.store, "job1", self.ws)

    def test_index_and_semantic_fill(self):
        chunks = self.engine.index_code_chunks("job1", self.ws)
        self.assertGreater(chunks, 0)
        self.assertEqual(
            self.store.count_embeddings("code_chunk", job_id="job1"),
            chunks)
        query = "quokka_ping account balance reconciliation"
        lexical = context.targeted_retrieval(
            self.store, "job1", self.ws, query)
        lexical_paths = [e["path"] for e in lexical["excerpts"]]
        self.assertIn("ping.py", lexical_paths)
        self.assertNotIn("books.py", lexical_paths)
        merged = self.engine.merged_retrieval(
            "job1", self.ws, query)
        merged_paths = [e["path"] for e in merged["excerpts"]]
        # Exact-symbol lexical hit stays first; semantic fills.
        self.assertEqual(merged_paths[0], "ping.py")
        self.assertIn("books.py", merged_paths)
        self.assertGreaterEqual(merged.get("semantic_excerpts", 0), 1)
        self.assertLessEqual(merged["retrieved_bytes"], 12000)

    def test_down_server_merged_equals_lexical(self):
        engine = embeddings.AssistEngine(
            self.store, client=FakeEmbedder(down=True))
        query = "quokka_ping"
        lexical = context.targeted_retrieval(
            self.store, "job1", self.ws, query)
        merged = engine.merged_retrieval("job1", self.ws, query)
        self.assertEqual(merged["excerpts"], lexical["excerpts"])


class RuntimeWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "autonomy")
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")
        self.project = os.path.join(self._tmp.name, "project")
        os.makedirs(self.project)
        with open(os.path.join(self.project, "calc.py"), "w") as f:
            f.write("def add(a, b):\n    return a - b\n")

    def _runtime(self, responses, fake=None):
        provider = scripted_provider(responses)
        runtime = Runtime(
            self.store, data_dir=self.data_dir, provider=provider,
            embedding_client=fake or FakeEmbedder())
        return runtime, provider

    def _responses(self):
        return [
            tool_call("read_file", {"path": "calc.py"}, "r1"),
            tool_call("edit_file",
                      {"path": "calc.py", "old_text": "return a - b",
                       "new_text": "return a + b"}, "e1"),
            {"content": "Fixed calc.py."},
        ]

    def _criteria(self):
        return [{"type": "file_contains", "path": "calc.py",
                 "text": "return a + b"}]

    def test_flag_off_full_tools_no_assist_events(self):
        runtime, provider = self._runtime(self._responses())
        job_id = runtime.create_job(
            "fix calc.py add function", project_path=self.project,
            criteria=self._criteria())
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        task_requests = [r for r in provider.state["requests"]
                         if "tools" in r]
        self.assertTrue(task_requests)
        names = [t["function"]["name"]
                 for t in task_requests[0]["tools"]]
        self.assertEqual(set(names), set(tools.REGISTRY))
        for req in task_requests:
            for msg in req["messages"]:
                self.assertNotIn("[embedding-assist",
                                 str(msg.get("content") or ""))
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertNotIn("embedding_assist", kinds)

    def test_flag_on_gates_tools_and_journals(self):
        # Seed a verified example similar to the task.
        engine = embeddings.AssistEngine(self.store,
                                         client=FakeEmbedder())
        steps = [{"tool": t, "args_hash": "a", "result_hash": "r"}
                 for t in ("read_file", "edit_file", "run_tests")]
        pid = self.store.add_procedure(
            "Fix the add function in calc.py", steps, job_id="seed")
        engine.record_procedure(
            {"id": pid, "title": "Fix the add function in calc.py",
             "steps": steps, "job_id": "seed", "task_id": ""})
        runtime, provider = self._runtime(self._responses())
        job_id = runtime.create_job(
            "fix calc.py add function", project_path=self.project,
            criteria=self._criteria(), embedding_assist=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        task_requests = [r for r in provider.state["requests"]
                         if "tools" in r]
        names = [t["function"]["name"]
                 for t in task_requests[0]["tools"]]
        self.assertLess(len(names), len(tools.REGISTRY))
        for core in embeddings.CORE_TOOLS:
            self.assertIn(core, names)
        self.assertIn("edit_file", names)
        joined = "\n".join(
            str(m.get("content") or "")
            for m in task_requests[0]["messages"])
        self.assertIn("[embedding-assist: verified examples", joined)
        self.assertIn("Fix the add function in calc.py", joined)
        events = [e for e in self.store.list_events(job_id)
                  if e["kind"] == "embedding_assist"]
        self.assertTrue(events)
        phases = {(e.get("data") or {}).get("phase") for e in events}
        self.assertIn("task_start", phases)
        self.assertIn("tool_gating", phases)
        # The verified procedure from this job was embedded.
        self.assertGreaterEqual(
            self.store.count_embeddings("procedure"), 2)

    def test_flag_off_context_byte_identical(self):
        captures = []
        for _ in range(2):
            store = Store(os.path.join(self._tmp.name,
                                       "run%d" % len(captures)))
            provider = scripted_provider(self._responses())
            runtime = Runtime(store, data_dir=self.data_dir,
                              provider=provider,
                              embedding_client=FakeEmbedder())
            job_id = runtime.create_job(
                "fix calc.py add function",
                project_path=self.project,
                criteria=self._criteria())
            runtime.run_job(job_id)
            req = [r for r in provider.state["requests"]
                   if "tools" in r][0]
            blob = json.dumps(
                {"messages": req["messages"], "tools": req["tools"]},
                sort_keys=True).replace(job_id, "JOB")
            captures.append(blob)
            store.close()
        self.assertEqual(captures[0], captures[1])

    def test_failure_recorded_and_caution_retrieved(self):
        runtime, _p = self._runtime([{"content": "Done."}])
        job_id = runtime.create_job(
            "fix calc.py add function", project_path=self.project,
            criteria=self._criteria(), embedding_assist=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "reported")
        self.assertEqual(self.store.count_embeddings("failure"), 1)
        engine = embeddings.AssistEngine(self.store,
                                         client=FakeEmbedder())
        text, meta = engine.retrieve_guidance(
            "fix calc.py add function")
        self.assertTrue(meta["caution"])
        self.assertIn("[embedding-assist caution]", text)

    def test_down_server_job_still_completes(self):
        runtime, provider = self._runtime(
            self._responses(), fake=FakeEmbedder(down=True))
        job_id = runtime.create_job(
            "fix calc.py add function", project_path=self.project,
            criteria=self._criteria(), embedding_assist=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete")
        task_requests = [r for r in provider.state["requests"]
                         if "tools" in r]
        names = [t["function"]["name"]
                 for t in task_requests[0]["tools"]]
        self.assertEqual(set(names), set(tools.REGISTRY))

    def test_transport_death_records_no_failure(self):
        # Provider transport dead: every tool call raises
        # URLError, retries exhaust. The model never acted, so
        # no failure caution may be recorded — infrastructure
        # death is not a model failure.
        import urllib.error

        def dead_provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"prompt_tokens": 1,
                                  "completion_tokens": 1,
                                  "total_tokens": 2},
                        "provider": "mock", "model": "mock-1",
                        "routing_reason": "test planner"}
            raise urllib.error.URLError("connection refused")

        runtime = Runtime(
            self.store, data_dir=self.data_dir,
            provider=dead_provider, embedding_client=FakeEmbedder())
        job_id = runtime.create_job(
            "fix calc.py add function", project_path=self.project,
            criteria=self._criteria(), embedding_assist=True)
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "budget_exhausted", job)
        self.assertEqual(job.get("exhausted_dimension"), "retries")
        self.assertEqual(self.store.count_embeddings("failure"), 0)
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("learning_skipped_transport", kinds)


if __name__ == "__main__":
    unittest.main()
