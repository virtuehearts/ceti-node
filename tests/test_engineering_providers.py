"""Provider manager store (Phase A.1 section 2).

Hermetic: the store lives in a temp dir, probes are injected or
served by a fake loopback endpoint, and no real key is ever used —
planted key-looking values must be rejected and never persisted.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering.providers import ProviderStore, validate_record

SECRET = "sk-plantedsecretvalue1234567890"


def local_record(**over):
    record = {"name": "local", "kind": "local_llama",
              "base": "http://127.0.0.1:8080/v1", "model": "local",
              "priority": 0, "allow_private_data": True}
    record.update(over)
    return record


def cloud_record(**over):
    record = {"name": "openrouter", "kind": "openrouter",
              "base": "https://openrouter.ai/api/v1",
              "model": "some/model:free", "key_env": "OPENROUTER_API_KEY",
              "priority": 10}
    record.update(over)
    return record


class ProviderBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "autonomy",
                                 "providers.json")
        self.store = ProviderStore(self.path)

    def file_text(self):
        with open(self.path, encoding="utf-8") as f:
            return f.read()


class CrudTests(ProviderBase):
    def test_upsert_get_list_delete(self):
        stored = self.store.upsert(local_record())
        self.assertEqual(stored["name"], "local")
        self.assertFalse(stored["external"])
        self.store.upsert(cloud_record())
        names = [r["name"] for r in self.store.list()]
        self.assertEqual(names, ["local", "openrouter"])
        self.assertEqual(self.store.get("openrouter")["model"],
                         "some/model:free")
        self.assertTrue(self.store.delete("openrouter"))
        self.assertFalse(self.store.delete("openrouter"))
        self.assertIsNone(self.store.get("openrouter"))

    def test_persistence_and_file_mode(self):
        self.store.upsert(local_record())
        reloaded = ProviderStore(self.path)
        self.assertEqual(reloaded.get("local")["base"],
                         "http://127.0.0.1:8080/v1")
        if os.name != "nt":
            self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        leftovers = [n for n in os.listdir(os.path.dirname(self.path))
                     if ".tmp-" in n]
        self.assertEqual(leftovers, [])

    def test_priority_ordering_and_set_priority(self):
        self.store.upsert(cloud_record(priority=10))
        self.store.upsert(local_record(priority=0))
        self.store.set_priority("openrouter", 1)
        self.assertEqual([r["name"] for r in self.store.list()],
                         ["local", "openrouter"])
        self.store.set_priority("local", 99)
        self.assertEqual([r["name"] for r in self.store.list()],
                         ["openrouter", "local"])
        with self.assertRaises(KeyError):
            self.store.set_priority("nope", 1)
        with self.assertRaises(ValueError):
            self.store.set_priority("local", -1)

    def test_update_preserves_created_and_capabilities(self):
        self.store.upsert(local_record())
        self.store.test("local", probe_fn=lambda *a, **kw: {
            "tool_calling": "verified", "context_limit": 8192,
            "structured_output": "verified", "latency_s": 0.1,
            "error": None, "error_kind": None})
        first = self.store.get("local")
        updated = self.store.upsert(local_record(model="other.gguf"))
        self.assertEqual(updated["created_at"], first["created_at"])
        self.assertEqual(updated["capabilities"]["tool_calling"],
                         "verified")
        self.assertEqual(updated["probed_at"], first["probed_at"])

    def test_corrupt_file_refuses_to_overwrite(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaises(ValueError):
            ProviderStore(self.path)


class ValidationTests(ProviderBase):
    def test_external_is_derived(self):
        record = validate_record(cloud_record(external=False))
        self.assertTrue(record["external"])
        record = validate_record(local_record(external=True))
        self.assertFalse(record["external"])

    def test_bad_base_kind_name_priority(self):
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(
                base="http://example.com/v1"))
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(kind="bogus"))
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(name="has space"))
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(priority=True))
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(price_prompt_per_1k=-1))
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(role_hint="boss"))

    def test_unknown_and_secret_fields_rejected(self):
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(api_key="whatever"))
        with self.assertRaises(ValueError):
            self.store.upsert(local_record(surprise_field=1))

    def test_key_material_rejected_everywhere(self):
        attempts = [
            local_record(key_env=SECRET),
            local_record(key_env="A" * 41),
            local_record(model="hf_12345678abcdef"),
            local_record(name="ghp_12345678"),
            cloud_record(key_env="nvapi-12345678"),
            local_record(capabilities={"note": SECRET}),
        ]
        for record in attempts:
            with self.assertRaises(ValueError, msg=record):
                self.store.upsert(record)
        # Nothing was persisted: either no file, or no planted key.
        if os.path.exists(self.path):
            self.assertNotIn(SECRET, self.file_text())
            self.assertNotIn("hf_12345678", self.file_text())

    def test_live_key_value_in_field_rejected(self):
        with patch.dict(os.environ,
                        {"OPENROUTER_API_KEY": "live-key-value-999"}):
            with self.assertRaises(ValueError):
                self.store.upsert(cloud_record(
                    model="live-key-value-999"))
        if os.path.exists(self.path):
            self.assertNotIn("live-key-value-999", self.file_text())

    def test_key_env_name_validation(self):
        with self.assertRaises(ValueError):
            self.store.upsert(cloud_record(key_env="openrouter-key"))
        stored = self.store.upsert(cloud_record(
            key_env="OPENROUTER_API_KEY"))
        self.assertEqual(stored["key_env"], "OPENROUTER_API_KEY")


class PublicViewTests(ProviderBase):
    def test_public_list_has_no_secrets(self):
        with patch.dict(os.environ,
                        {"OPENROUTER_API_KEY": "live-key-value-999"}):
            self.store.upsert(cloud_record())
            public = self.store.public_list()
        self.assertEqual(len(public), 1)
        entry = public[0]
        self.assertEqual(entry["key_env"], "OPENROUTER_API_KEY")
        self.assertTrue(entry["key_configured"])
        dumped = json.dumps(public)
        self.assertNotIn("live-key-value-999", dumped)
        self.assertNotIn("api_key", dumped)

    def test_key_configured_false_when_env_missing(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENROUTER_API_KEY", None)
            self.store.upsert(cloud_record())
            entry = self.store.public_list()[0]
        self.assertFalse(entry["key_configured"])


class ProbeTests(ProviderBase):
    def test_test_stores_capabilities_and_probed_at(self):
        self.store.upsert(local_record())
        result = self.store.test("local", probe_fn=lambda *a, **kw: {
            "tool_calling": "verified", "context_limit": 8192,
            "structured_output": "verified", "latency_s": 0.05,
            "error": None, "error_kind": None})
        self.assertEqual(result["tool_calling"], "verified")
        self.assertEqual(result["name"], "local")
        stored = ProviderStore(self.path).get("local")
        self.assertEqual(stored["capabilities"]["context_limit"], 8192)
        self.assertIsNotNone(stored["probed_at"])

    def test_test_distinguishes_error_kinds(self):
        self.store.upsert(local_record())
        for kind in ("auth", "unreachable", "model_missing", "timeout"):
            result = self.store.test(
                "local", probe_fn=lambda *a, _k=kind, **kw: {
                    "tool_calling": "unknown", "context_limit": None,
                    "structured_output": "unknown", "latency_s": 0.01,
                    "error": "x", "error_kind": _k})
            self.assertEqual(result["error_kind"], kind)
            stored = self.store.get("local")
            self.assertEqual(stored["capabilities"]["error_kind"], kind)

    def test_test_probe_exception_is_stored_not_raised(self):
        self.store.upsert(local_record())

        def boom(*a, **kw):
            raise RuntimeError("kaboom")

        result = self.store.test("local", probe_fn=boom)
        self.assertEqual(result["tool_calling"], "unknown")
        self.assertIn("RuntimeError", result["error"])

    def test_test_unknown_provider(self):
        with self.assertRaises(KeyError):
            self.store.test("nope")

    def test_test_against_fake_endpoint(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/v1/models":
                    self._json({"data": [{"id": "local"}]})
                elif self.path == "/props":
                    self._json({"model_path": "/m/local.gguf",
                                "default_generation_settings":
                                    {"n_ctx": 16384}})
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                self._json({"choices": [{"message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": "c1", "type": "function",
                                    "function": {
                                        "name": "ceti_ping",
                                        "arguments": '{"value": "ok"}'}}]}}]})
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        self.store.upsert(local_record(
            base="http://127.0.0.1:%d/v1" % port))
        result = self.store.test("local", timeout=5)
        self.assertEqual(result["tool_calling"], "verified")
        self.assertEqual(result["context_limit"], 16384)


class RouterBridgeTests(ProviderBase):
    def test_store_wins_over_env_local(self):
        self.store.upsert(local_record(model="Qwen.gguf"))
        profiles = self.store.to_router_profiles(env={})
        locals_ = [p for p in profiles if p.name == "local"]
        self.assertEqual(len(locals_), 1)
        self.assertEqual(locals_[0].model, "Qwen.gguf")

    def test_disabled_store_record_suppresses_env_twin(self):
        self.store.upsert(cloud_record(enabled=False))
        profiles = self.store.to_router_profiles(
            env={"OPENROUTER_API_KEY": "x"})
        self.assertNotIn("openrouter", [p.name for p in profiles])

    def test_env_profiles_merge_when_store_silent(self):
        profiles = self.store.to_router_profiles(
            env={"OPENROUTER_API_KEY": "x"})
        names = [p.name for p in profiles]
        self.assertIn("local", names)
        self.assertIn("openrouter", names)

    def test_priority_order_and_capability_context(self):
        self.store.upsert(cloud_record(priority=10))
        self.store.upsert(local_record(priority=0))
        self.store.test("openrouter", probe_fn=lambda *a, **kw: {
            "tool_calling": "verified", "context_limit": 128000,
            "structured_output": "verified", "latency_s": 0.1,
            "error": None, "error_kind": None})
        profiles = self.store.to_router_profiles(env={},
                                                 include_env=False)
        self.assertEqual([p.name for p in profiles],
                         ["local", "openrouter"])
        self.assertEqual(profiles[1].context_limit, 128000)
        self.assertEqual(profiles[1].key_env, "OPENROUTER_API_KEY")

    def test_role_hint_reaches_router_profile(self):
        self.store.upsert(local_record(role_hint="reasoner"))
        profiles = self.store.to_router_profiles(env={},
                                                 include_env=False)
        self.assertEqual(profiles[0].role, "reasoner")

    def test_empty_model_record_skipped(self):
        self.store.upsert({"name": "ollama", "kind": "ollama",
                           "base": "http://127.0.0.1:11434/v1",
                           "model": "", "enabled": True, "priority": 5})
        profiles = self.store.to_router_profiles(env={},
                                                 include_env=False)
        self.assertEqual(profiles, [])


class SeedTests(ProviderBase):
    def _health(self, models):
        return {"ollama": {"models": models}}

    def test_seed_creates_local_and_ollama(self):
        created = self.store.seed_defaults(
            health_fn=lambda: self._health(["qwen2.5:3b"]))
        self.assertEqual({r["name"] for r in created},
                         {"local", "ollama"})
        local = self.store.get("local")
        self.assertEqual(local["kind"], "local_llama")
        self.assertIn("127.0.0.1", local["base"])
        ollama = self.store.get("ollama")
        self.assertEqual(ollama["model"], "qwen2.5:3b")
        self.assertTrue(ollama["enabled"])

    def test_seed_ollama_without_models_waits_disabled(self):
        self.store.seed_defaults(health_fn=lambda: self._health([]))
        ollama = self.store.get("ollama")
        self.assertEqual(ollama["model"], "")
        self.assertFalse(ollama["enabled"])

    def test_seed_never_overwrites_operator_edits(self):
        self.store.seed_defaults(
            health_fn=lambda: self._health(["qwen2.5:3b"]))
        self.store.upsert(local_record(model="operator-choice.gguf",
                                       priority=3))
        created = self.store.seed_defaults(
            health_fn=lambda: self._health(["other:1b"]))
        self.assertEqual(created, [])
        local = self.store.get("local")
        self.assertEqual(local["model"], "operator-choice.gguf")
        self.assertEqual(local["priority"], 3)
        self.assertEqual(self.store.get("ollama")["model"],
                         "qwen2.5:3b")


if __name__ == "__main__":
    unittest.main()
