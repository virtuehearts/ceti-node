"""Live inference detection + telemetry (Phase A.1 sections 1-2).

Hermetic: fake stdlib HTTP servers on loopback stand in for
llama.cpp / Ollama / OpenAI-compatible endpoints. GPU tests inject
canned nvidia-smi / vulkaninfo / llama output through the runner
seam and must pass on a GPU-less box.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import inference


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeEndpoint:
    """Configurable fake llama/Ollama/OpenAI endpoint."""

    def __init__(self, health_status=200, props=None, props_status=200,
                 models=None, chat_mode="structured", tags=None,
                 require_key=None, chat_delay=0.0, stream_timings=True,
                 stream_delay=0.05):
        self.health_status = health_status
        self.props = props if props is not None else {
            "model_path": "/models/Qwen3.5-0.8B-Q4_K_M.gguf",
            "default_generation_settings": {"n_ctx": 8192}}
        self.props_status = props_status
        self.models = models if models is not None else [
            {"id": "test-model", "context_length": 4096}]
        self.chat_mode = chat_mode
        self.tags = tags if tags is not None else {"models": [
            {"name": "qwen2.5:3b"}, {"name": "llama3.2:1b"}]}
        self.require_key = require_key
        self.chat_delay = chat_delay
        self.stream_timings = stream_timings
        self.stream_delay = stream_delay
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, status, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self):
                if outer.require_key is None:
                    return True
                return self.headers.get("Authorization") == \
                    "Bearer " + outer.require_key

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                if self.path == "/health":
                    self._json(outer.health_status,
                               {"status": "ok"}
                               if outer.health_status == 200
                               else {"status": "loading"})
                elif self.path == "/props":
                    self._json(outer.props_status, outer.props)
                elif self.path == "/v1/models":
                    if not self._authorized():
                        self._json(401, {"error": {"message": "bad key"}})
                    else:
                        self._json(200, {"data": outer.models})
                elif self.path == "/api/tags":
                    self._json(200, outer.tags)
                else:
                    self._json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                outer.requests.append(("POST", self.path))
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                if self.path != "/v1/chat/completions":
                    self._json(404, {"error": {"message": "not found"}})
                    return
                if not self._authorized():
                    self._json(401, {"error": {"message": "bad key"}})
                    return
                if payload.get("stream"):
                    self._stream()
                    return
                if outer.chat_delay:
                    time.sleep(outer.chat_delay)
                mode = outer.chat_mode
                if mode == "structured":
                    message = {"role": "assistant", "content": None,
                               "tool_calls": [{
                                   "id": "c1", "type": "function",
                                   "function": {
                                       "name": "ceti_ping",
                                       "arguments": '{"value": "ok"}'}}]}
                    self._json(200, {"choices": [{"message": message}],
                                     "usage": {"prompt_tokens": 5,
                                               "completion_tokens": 3}})
                elif mode == "text":
                    message = {"role": "assistant", "content":
                               '<tool_call>{"name": "ceti_ping", '
                               '"arguments": {"value": "ok"}}'
                               '</tool_call>'}
                    self._json(200, {"choices": [{"message": message}]})
                elif mode == "plain":
                    message = {"role": "assistant", "content": "ok"}
                    self._json(200, {"choices": [{"message": message}]})
                elif mode == "tools_rejected":
                    self._json(400, {"error": {"message":
                                                "tools are not supported "
                                                "by this model"}})
                elif mode == "model_404":
                    self._json(404, {"error": {"message":
                                                "model not found"}})
                else:
                    self._json(500, {"error": {"message": "boom"}})

            def _stream(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def send(obj):
                    self.wfile.write(b"data: " + json.dumps(obj).encode()
                                     + b"\n\n")
                    self.wfile.flush()

                time.sleep(outer.stream_delay)
                send({"choices": [{"delta":
                                   {"reasoning_content": "thinking"},
                                   "finish_reason": None}]})
                send({"choices": [{"delta": {"content": "Hel"},
                                   "finish_reason": None}]})
                time.sleep(0.02)
                send({"choices": [{"delta": {"content": "lo"},
                                   "finish_reason": None}]})
                time.sleep(0.02)
                final = {"choices": [{"delta": {},
                                      "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 5,
                                   "completion_tokens": 10,
                                   "total_tokens": 15}}
                if outer.stream_timings:
                    final["timings"] = {"prompt_ms": 120.0,
                                        "prompt_per_second": 41.7,
                                        "predicted_ms": 235.0,
                                        "predicted_per_second": 42.5}
                send(final)
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # The timeout test deliberately abandons a response
        # mid-write; keep the resulting BrokenPipe out of the log.
        self.server.handle_error = lambda *a: None
        self.port = self.server.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class InferenceBase(unittest.TestCase):
    def setUp(self):
        self._servers = []
        self.addCleanup(self._close_servers)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _close_servers(self):
        for srv in self._servers:
            srv.close()

    def endpoint(self, **kw):
        srv = FakeEndpoint(**kw)
        self._servers.append(srv)
        return srv


class DetectTests(InferenceBase):
    def test_not_installed(self):
        state = inference.detect_llama_server(
            chat_port=closed_port(), embed_port=closed_port(),
            timeout=0.5, finder=lambda: None, pid_dir=self._tmp.name)
        self.assertEqual(state["state"], "not_installed")
        self.assertIsNone(state["binary"])
        self.assertIsNone(state["build"])
        self.assertFalse(state["chat"]["healthy"])
        self.assertFalse(state["embed"]["healthy"])

    def test_installed_not_running(self):
        state = inference.detect_llama_server(
            chat_port=closed_port(), embed_port=closed_port(),
            timeout=0.5, finder=lambda: "/fake/llama",
            build_fn=lambda p: 11941, pid_dir=self._tmp.name)
        self.assertEqual(state["state"], "installed_not_running")
        self.assertEqual(state["binary"], "/fake/llama")
        self.assertEqual(state["build"], 11941)

    def test_running_with_props_and_pid(self):
        srv = self.endpoint()
        with open(os.path.join(self._tmp.name,
                               "server-%d.pid" % srv.port), "w") as f:
            f.write(str(os.getpid()))
        state = inference.detect_llama_server(
            chat_port=srv.port, embed_port=closed_port(), timeout=2,
            finder=lambda: "/fake/llama", build_fn=lambda p: 11941,
            pid_dir=self._tmp.name)
        self.assertEqual(state["state"], "running")
        chat = state["chat"]
        self.assertTrue(chat["healthy"])
        self.assertEqual(chat["model"], "Qwen3.5-0.8B-Q4_K_M.gguf")
        self.assertEqual(chat["n_ctx"], 8192)
        self.assertEqual(chat["pid"], os.getpid())
        self.assertFalse(state["embed"]["healthy"])

    def test_running_via_props_when_health_loading(self):
        srv = self.endpoint(health_status=503)
        state = inference.detect_llama_server(
            chat_port=srv.port, embed_port=closed_port(), timeout=2,
            finder=lambda: "/fake/llama", pid_dir=self._tmp.name)
        self.assertTrue(state["chat"]["healthy"])
        self.assertEqual(state["state"], "running")

    def test_dead_pid_file_is_not_reported(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        srv = self.endpoint()
        with open(os.path.join(self._tmp.name,
                               "server-%d.pid" % srv.port), "w") as f:
            f.write(str(proc.pid))
        state = inference.detect_llama_server(
            chat_port=srv.port, embed_port=closed_port(), timeout=2,
            finder=lambda: "/fake/llama", pid_dir=self._tmp.name)
        self.assertTrue(state["chat"]["healthy"])
        self.assertIsNone(state["chat"]["pid"])

    def test_healthy_probe_wins_over_missing_binary(self):
        srv = self.endpoint()
        state = inference.detect_llama_server(
            chat_port=srv.port, embed_port=closed_port(), timeout=2,
            finder=lambda: None, pid_dir=self._tmp.name)
        self.assertEqual(state["state"], "running")
        self.assertIsNone(state["binary"])


class GpuTests(InferenceBase):
    def test_gpu_less_box_is_honest(self):
        report = inference.gpu_backends(
            runner=lambda argv, timeout=10: (None, "", "no such file"),
            which=lambda name: None, finder=lambda: None)
        self.assertFalse(report["nvidia"]["present"])
        self.assertIn("nvidia-smi", report["nvidia"]["reason"])
        self.assertFalse(report["vulkan"]["present"])
        self.assertIn("vulkaninfo", report["vulkan"]["reason"])
        self.assertFalse(report["cuda"]["present"])
        self.assertIn("reason", report["cuda"])
        self.assertGreaterEqual(report["cpu"]["cores"], 1)

    def test_nvidia_canned_output_parsed(self):
        def runner(argv, timeout=10):
            if "nvidia-smi" in argv[0]:
                return (0, "NVIDIA GeForce RTX 3060 Laptop GPU, 42, "
                           "2048, 6144, 550.54\n", "")
            if "--list-devices" in argv:
                return (0, "Available devices:\n  CUDA0: NVIDIA GeForce "
                           "RTX 3060 (6144 MiB)\n", "")
            return (1, "", "unexpected")
        report = inference.gpu_backends(
            runner=runner,
            which=lambda name: "/usr/bin/" + name
            if name == "nvidia-smi" else None,
            llama_binary="/fake/llama")
        nvidia = report["nvidia"]
        self.assertTrue(nvidia["present"])
        self.assertEqual(nvidia["name"],
                         "NVIDIA GeForce RTX 3060 Laptop GPU")
        self.assertEqual(nvidia["util_pct"], 42)
        self.assertEqual(nvidia["vram_used_mb"], 2048)
        self.assertEqual(nvidia["vram_total_mb"], 6144)
        self.assertEqual(nvidia["driver"], "550.54")
        self.assertTrue(report["cuda"]["present"])
        self.assertEqual(report["cuda"]["llama_backend"], "cuda")
        self.assertFalse(report["vulkan"]["present"])

    def test_nvidia_smi_failure_is_not_fabricated(self):
        report = inference.gpu_backends(
            runner=lambda argv, timeout=10: (9, "", "driver mismatch"),
            which=lambda name: "/usr/bin/nvidia-smi"
            if name == "nvidia-smi" else None,
            finder=lambda: None)
        self.assertFalse(report["nvidia"]["present"])
        self.assertIn("rc=9", report["nvidia"]["reason"])
        self.assertFalse(report["cuda"]["present"])

    def test_vulkan_via_vulkaninfo(self):
        def runner(argv, timeout=10):
            if "vulkaninfo" in argv[0]:
                return (0, "Devices:\n GPU0:\n  deviceName = "
                           "llvmpipe (LLVM 17)\n", "")
            return (0, "Available devices:\n  (none)\n", "")
        report = inference.gpu_backends(
            runner=runner,
            which=lambda name: "/usr/bin/vulkaninfo"
            if name == "vulkaninfo" else None,
            llama_binary="/fake/llama")
        self.assertTrue(report["vulkan"]["present"])
        self.assertEqual(report["vulkan"]["devices"],
                         ["llvmpipe (LLVM 17)"])

    def test_vulkan_via_llama_devices(self):
        def runner(argv, timeout=10):
            return (0, "Available devices:\n  Vulkan0: Intel UHD "
                       "(16384 MiB)\n", "")
        report = inference.gpu_backends(
            runner=runner, which=lambda name: None,
            llama_binary="/fake/llama")
        self.assertTrue(report["vulkan"]["present"])
        self.assertEqual(report["cuda"]["llama_backend"], "vulkan")

    def test_llama_no_devices_reason(self):
        report = inference.gpu_backends(
            runner=lambda argv, timeout=10: (
                0, "Available devices:\n  (none)\n", ""),
            which=lambda name: None, llama_binary="/fake/llama")
        self.assertFalse(report["vulkan"]["present"])
        self.assertIn("no devices", report["vulkan"]["reason"])


class ServiceHealthTests(InferenceBase):
    def test_all_down_not_ready_with_install_fix(self):
        with patch.object(inference, "_ollama_binary",
                          return_value=None):
            health = inference.service_health(
                chat_port=closed_port(), embed_port=closed_port(),
                ollama_port=closed_port(), timeout=0.5,
                finder=lambda: None, pid_dir=self._tmp.name)
        self.assertFalse(health["ready"])
        self.assertEqual(health["chat"]["state"], "not_installed")
        self.assertIn("doctor --install", health["chat"]["fix"])
        self.assertEqual(health["ollama"]["state"], "not_installed")
        self.assertIn("not installed", health["ollama"]["fix"])

    def test_installed_not_running_fix_mentions_autostart(self):
        health = inference.service_health(
            chat_port=closed_port(), embed_port=closed_port(),
            ollama_port=closed_port(), timeout=0.5,
            finder=lambda: "/fake/llama", build_fn=lambda p: 11941,
            pid_dir=self._tmp.name)
        self.assertFalse(health["ready"])
        self.assertEqual(health["chat"]["state"], "not_running")
        self.assertIn("CETI_AUTOSTART_LOCAL=1", health["chat"]["fix"])
        self.assertIn("Servers card", health["chat"]["fix"])

    def test_ready_requires_chat_and_embed(self):
        chat = self.endpoint()
        health = inference.service_health(
            chat_port=chat.port, embed_port=closed_port(),
            ollama_port=closed_port(), timeout=1,
            finder=lambda: "/fake/llama", pid_dir=self._tmp.name)
        self.assertTrue(health["chat"]["healthy"])
        self.assertFalse(health["ready"])
        embed = self.endpoint()
        health = inference.service_health(
            chat_port=chat.port, embed_port=embed.port,
            ollama_port=closed_port(), timeout=1,
            finder=lambda: "/fake/llama", pid_dir=self._tmp.name)
        self.assertTrue(health["ready"])
        self.assertIsNone(health["chat"]["fix"])

    def test_ollama_running_lists_models(self):
        srv = self.endpoint()
        status = inference.ollama_status(port=srv.port, timeout=2)
        self.assertEqual(status["state"], "running")
        self.assertEqual(status["models"],
                         ["qwen2.5:3b", "llama3.2:1b"])
        self.assertEqual(status["model"], "qwen2.5:3b")

    def test_ollama_installed_not_running(self):
        with patch.object(inference, "_ollama_binary",
                          return_value="/fake/ollama"):
            status = inference.ollama_status(port=closed_port(),
                                             timeout=0.5)
        self.assertEqual(status["state"], "not_running")
        self.assertIn("ollama serve", status["fix"])


class EnsureTests(InferenceBase):
    def _health(self, ready):
        svc = {"healthy": ready, "fix": None if ready else "start it"}
        return {"ready": ready, "chat": dict(svc), "embed": dict(svc),
                "fix": None if ready else "start it"}

    def _model_files(self):
        chat = os.path.join(self._tmp.name, "chat.gguf")
        embed = os.path.join(self._tmp.name, "embed.gguf")
        for path in (chat, embed):
            with open(path, "wb") as f:
                f.write(b"GGUF")
        return chat, embed

    def test_unauthorized_starts_nothing(self):
        calls = []
        result = inference.ensure_local_inference(
            authorized=False,
            ensure_fn=lambda *a: calls.append(a),
            health_fn=lambda: self._health(False))
        self.assertEqual(calls, [])
        self.assertFalse(result["started"])
        self.assertEqual(result["state"], "disabled")
        self.assertIn("CETI_AUTOSTART_LOCAL=1", result["fix"])

    def test_authorized_already_running_no_double_start(self):
        calls = []
        result = inference.ensure_local_inference(
            authorized=True,
            ensure_fn=lambda *a: calls.append(a),
            health_fn=lambda: self._health(True))
        self.assertEqual(calls, [])
        self.assertTrue(result["already_running"])
        self.assertTrue(result["ready"])

    def test_authorized_starts_and_reprobes(self):
        chat, embed = self._model_files()
        states = iter([self._health(False), self._health(True)])
        calls = []

        def ensure_fn(chat_path, embed_path, gpu, ctx):
            calls.append((chat_path, embed_path, gpu, ctx))
            return True, True

        result = inference.ensure_local_inference(
            authorized=True, chat_model=chat, embed_model=embed,
            gpu=False, ctx=16384, ensure_fn=ensure_fn,
            health_fn=lambda: next(states))
        self.assertTrue(result["started"])
        self.assertTrue(result["ready"])
        self.assertEqual(calls, [(chat, embed, False, 16384)])

    def test_authorized_start_failure_reports_real_health(self):
        chat, embed = self._model_files()

        def ensure_fn(*a):
            raise RuntimeError("no binary")

        result = inference.ensure_local_inference(
            authorized=True, chat_model=chat, embed_model=embed,
            gpu=False, ensure_fn=ensure_fn,
            health_fn=lambda: self._health(False))
        self.assertEqual(result["state"], "error")
        self.assertFalse(result["ready"])
        self.assertIn("RuntimeError", result["detail"])

    def test_invalid_ctx_and_missing_model_refuse(self):
        chat, embed = self._model_files()
        calls = []
        result = inference.ensure_local_inference(
            authorized=True, chat_model=chat, embed_model=embed,
            gpu=False, ctx=4096,
            ensure_fn=lambda *a: calls.append(a),
            health_fn=lambda: self._health(False))
        self.assertEqual(result["state"], "error")
        self.assertEqual(calls, [])
        result = inference.ensure_local_inference(
            authorized=True, chat_model="/nope/missing.gguf",
            embed_model=embed, gpu=False,
            ensure_fn=lambda *a: calls.append(a),
            health_fn=lambda: self._health(False))
        self.assertEqual(result["state"], "error")
        self.assertIn("not found", result["detail"])
        self.assertEqual(calls, [])

    def test_autostart_setting(self):
        self.assertTrue(inference.autostart_authorized(
            {"CETI_AUTOSTART_LOCAL": "1"}))
        self.assertFalse(inference.autostart_authorized({}))
        self.assertFalse(inference.autostart_authorized(
            {"CETI_AUTOSTART_LOCAL": "0"}))


class CapabilityTests(InferenceBase):
    def test_verified_structured_tool_call(self):
        srv = self.endpoint()
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=5)
        self.assertEqual(result["tool_calling"], "verified")
        self.assertEqual(result["structured_output"], "verified")
        self.assertEqual(result["context_limit"], 8192)
        self.assertTrue(result["model_listed"])
        self.assertIsNotNone(result["latency_s"])
        self.assertIsNone(result["error_kind"])

    def test_text_tool_call(self):
        srv = self.endpoint(chat_mode="text")
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=5)
        self.assertEqual(result["tool_calling"], "text")
        self.assertEqual(result["structured_output"], "unknown")

    def test_unsupported_plain_answer(self):
        srv = self.endpoint(chat_mode="plain")
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=5)
        self.assertEqual(result["tool_calling"], "unsupported")
        self.assertIsNone(result["error_kind"])

    def test_unsupported_tools_rejected(self):
        srv = self.endpoint(chat_mode="tools_rejected")
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=5)
        self.assertEqual(result["tool_calling"], "unsupported")
        self.assertIn("rejected the tools", result["error"])

    def test_context_from_models_entry_without_props(self):
        srv = self.endpoint(props_status=404)
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=5)
        self.assertEqual(result["context_limit"], 4096)

    def test_alias_model_accepted_by_server(self):
        srv = self.endpoint(models=[{"id": "Qwen.gguf"}])
        result = inference.model_capabilities(
            srv.base + "/v1", "local", timeout=5)
        self.assertEqual(result["tool_calling"], "verified")
        self.assertFalse(result["model_listed"])

    def test_model_listed_by_basename_of_path_id(self):
        # llama.cpp lists the full GGUF path as the model id.
        srv = self.endpoint(models=[
            {"id": "/home/op/models/Qwen3.5-0.8B-Q4_K_M.gguf"}])
        result = inference.model_capabilities(
            srv.base + "/v1", "Qwen3.5-0.8B-Q4_K_M.gguf", timeout=5)
        self.assertTrue(result["model_listed"])
        self.assertEqual(result["tool_calling"], "verified")

    def test_model_missing(self):
        srv = self.endpoint(models=[{"id": "other-model"}],
                            chat_mode="model_404")
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=5)
        self.assertEqual(result["error_kind"], "model_missing")
        self.assertEqual(result["tool_calling"], "unknown")

    def test_auth_failed_and_key_never_returned(self):
        srv = self.endpoint(require_key="right-key-value")
        with patch.dict(os.environ,
                        {"CETI_TEST_KEY": "wrong-key-value"}):
            result = inference.model_capabilities(
                srv.base + "/v1", "test-model",
                key_env="CETI_TEST_KEY", timeout=5)
        self.assertEqual(result["error_kind"], "auth")
        self.assertNotIn("wrong-key-value", json.dumps(result))
        self.assertNotIn("right-key-value", json.dumps(result))

    def test_auth_missing_env_short_circuits(self):
        srv = self.endpoint()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CETI_MISSING_KEY", None)
            result = inference.model_capabilities(
                srv.base + "/v1", "test-model",
                key_env="CETI_MISSING_KEY", timeout=5)
        self.assertEqual(result["error_kind"], "auth")
        self.assertIn("CETI_MISSING_KEY", result["error"])
        self.assertEqual(srv.requests, [])

    def test_unreachable(self):
        result = inference.model_capabilities(
            "http://127.0.0.1:%d/v1" % closed_port(), "test-model",
            timeout=1)
        self.assertEqual(result["error_kind"], "unreachable")
        self.assertEqual(result["tool_calling"], "unknown")

    def test_timeout(self):
        srv = self.endpoint(chat_delay=1.2)
        result = inference.model_capabilities(
            srv.base + "/v1", "test-model", timeout=0.25)
        self.assertEqual(result["error_kind"], "timeout")

    def test_invalid_base_and_empty_model(self):
        result = inference.model_capabilities(
            "http://example.com/v1", "test-model")
        self.assertEqual(result["error_kind"], "http")
        srv = self.endpoint()
        result = inference.model_capabilities(srv.base + "/v1", "")
        self.assertEqual(result["error_kind"], "model_missing")


class StreamTests(InferenceBase):
    def test_stream_metrics_with_timings(self):
        srv = self.endpoint(stream_delay=0.05)
        result = inference.stream_metrics(
            srv.base + "/v1", "test-model",
            [{"role": "user", "content": "hi"}], timeout=5)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["content"], "Hello")
        self.assertEqual(result["reasoning"], "thinking")
        self.assertGreaterEqual(result["ttft_s"], 0.04)
        self.assertEqual(result["prompt_s"], 0.12)
        self.assertEqual(result["prompt_tok_s"], 41.7)
        self.assertEqual(result["decode_tok_s"], 42.5)
        self.assertEqual(result["decode_source"], "timings")
        self.assertEqual(result["usage"]["completion_tokens"], 10)
        self.assertEqual(result["finish_reason"], "stop")
        self.assertGreaterEqual(result["total_s"], result["ttft_s"])

    def test_stream_metrics_computed_decode(self):
        srv = self.endpoint(stream_timings=False, stream_delay=0.02)
        result = inference.stream_metrics(
            srv.base + "/v1", "test-model",
            [{"role": "user", "content": "hi"}], timeout=5)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["decode_source"], "computed")
        self.assertGreater(result["decode_tok_s"], 0)
        self.assertIsNone(result["prompt_s"])

    def test_stream_unreachable_and_auth(self):
        result = inference.stream_metrics(
            "http://127.0.0.1:%d/v1" % closed_port(), "test-model",
            [{"role": "user", "content": "hi"}], timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "unreachable")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CETI_MISSING_KEY", None)
            result = inference.stream_metrics(
                "http://127.0.0.1:9/v1", "test-model", [],
                key_env="CETI_MISSING_KEY")
        self.assertEqual(result["error_kind"], "auth")


class MemoryTests(InferenceBase):
    def test_runtime_memory_shape(self):
        mem = inference.runtime_memory()
        self.assertEqual(mem["pid"], os.getpid())
        # RSS is measured on Linux; elsewhere the reason must say so.
        self.assertTrue(mem["rss_mb"] is None
                        or mem["rss_mb"] > 0)
        if mem["rss_mb"] is None:
            self.assertTrue(mem["reason"])
        self.assertTrue(mem["ram_total_mb"] is None
                        or mem["ram_total_mb"] > 0)


if __name__ == "__main__":
    unittest.main()
