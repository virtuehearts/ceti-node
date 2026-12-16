"""CETI code web routes + UI static checks.

Runs the real Handler on a temp data dir. Route logic is exercised
against a fake bridge (injected via the _engineering_bridge_factory
test seam) and end-to-end against the real bridge with Popen
mocked. No network beyond loopback, no spend.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, ROOT)

from hub import web as web_mod  # noqa: E402
from hub.console_bridge import ConsoleBridge, Profile  # noqa: E402
from hub.identity import ensure_identity  # noqa: E402

Handler = web_mod.Handler
JOB_ID = "a" * 32


class FakeBridge:
    """Records calls; raises bridge-style errors on cue."""

    def __init__(self):
        self.calls = []
        self.approvals_data = [{
            "id": "appr1", "job_id": JOB_ID, "status": "pending",
            "action": "run build command: make all",
            "detail": "", "created_at": 1.0, "decided_at": None,
            "note": "",
        }]

    def profiles_public(self):
        self.calls.append(("profiles_public",))
        return [{"name": "local", "provider": "local", "model": "m",
                 "key_configured": False}]

    def list_jobs(self, limit=50):
        self.calls.append(("list_jobs", limit))
        return [{"id": JOB_ID, "status": "queued", "goal": "audit"}]

    def start(self, goal, profile, acceptance_criteria=None,
              project=None, budget_preset=None, budgets=None,
              clarify=True):
        self.calls.append(("start", goal, profile,
                           acceptance_criteria, project,
                           budget_preset, budgets, clarify))
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Goal must contain 1-12000 characters")
        if profile != "local":
            raise ValueError("Unknown operator-configured profile")
        if budget_preset not in (None, "quick", "standard", "deep",
                                 "custom"):
            raise ValueError("budget_preset must be quick, standard, "
                             "deep, or custom")
        return {"id": JOB_ID, "status": "queued", "worker_active": True}

    def providers_public(self):
        self.calls.append(("providers_public",))
        return {"available": True, "providers": [
            {"name": "local", "kind": "local_llama", "model": "m",
             "key_configured": False, "priority": 0}]}

    def provider_upsert(self, record):
        self.calls.append(("provider_upsert", record))
        if not isinstance(record, dict) or not record.get("name"):
            raise ValueError("provider record must be an object")
        return {"provider": {"name": record["name"]}}

    def provider_test(self, name):
        self.calls.append(("provider_test", name))
        return {"provider": name, "result": {
            "tool_calling": "verified", "context_limit": 8192,
            "error": None, "error_kind": None}}

    def provider_delete(self, name):
        self.calls.append(("provider_delete", name))
        return {"deleted": name}

    def provider_priority(self, name, priority):
        self.calls.append(("provider_priority", name, priority))
        return {"provider": name, "priority": priority}

    def budget_presets(self):
        self.calls.append(("budget_presets",))
        return {"standard": {"max_calls": 60}}

    def authorize_more(self, job_id, extra):
        self.calls.append(("authorize_more", job_id, extra))
        return {"job_id": job_id, "authorized": extra}

    def propose_criteria(self, goal, profile_name=None):
        self.calls.append(("propose_criteria", goal, profile_name))
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Goal must contain 1-12000 characters")
        return {"proposals": [
            {"criterion": "file:artifacts/report.md",
             "kind": "file", "reason": "report artifact"},
            {"criterion": "receipt", "kind": "receipt",
             "reason": "chain verifies"}],
            "note": "drafts"}

    def manual_terminal(self, job_id, command):
        self.calls.append(("manual_terminal", job_id, command))
        if not command:
            raise ValueError("command must be 1-2000 characters")
        return {"job_id": job_id, "actor": "operator", "ok": True,
                "exit_code": 0, "output": "done"}

    def switch_model(self, job_id, provider_name):
        self.calls.append(("switch_model", job_id, provider_name))
        return {"job_id": job_id, "provider": provider_name}

    def model_review(self, job_id):
        self.calls.append(("model_review", job_id))
        return {"ok": True, "review": "looks sound",
                "advisory_only": True, "verified": False}

    def status(self, jid):
        self.calls.append(("status", jid))
        if jid == "b" * 32:
            raise FileNotFoundError("unknown job")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", jid or ""):
            raise ValueError("Invalid job ID")
        return {"id": jid, "status": "running", "worker_active": True}

    def events(self, jid, after_seq=0):
        self.calls.append(("events", jid, after_seq))
        return {"job_id": jid, "status": "running",
                "events": [{"seq": after_seq + 1, "tool": "diagnose"}],
                "next_seq": after_seq + 1, "has_more": False}

    def resume(self, jid):
        self.calls.append(("resume", jid))
        raise RuntimeError("Job already running")

    def pause(self, jid):
        self.calls.append(("pause", jid))
        return {"id": jid, "status": "paused"}

    def cancel(self, jid):
        self.calls.append(("cancel", jid))
        return {"id": jid, "status": "cancelled"}

    def steer(self, jid, message):
        self.calls.append(("steer", jid, message))
        if not message:
            raise ValueError("Steer message must contain 1-4000 characters")
        return {"id": jid, "status": "running", "steer_queued": True}

    def chat(self, jid, message):
        self.calls.append(("chat", jid, message))
        if not message:
            raise ValueError("Chat message must contain 1-4000 characters")
        return {"ok": True, "answer": "Per the record [E1].",
                "citations": [{"tag": "E1", "kind": "job",
                               "ref": jid, "label": "job"}],
                "fallback": False, "proposal": None}

    def chat_history(self, jid):
        self.calls.append(("chat_history", jid))
        return {"entries": [], "pending_proposals": [],
                "clarification": None, "interrupt": None}

    def confirm_steer(self, jid, proposal_id, interrupt=False):
        self.calls.append(("confirm_steer", jid, proposal_id, interrupt))
        if not proposal_id:
            raise ValueError("proposal_id is required")
        return {"id": jid, "status": "running",
                "steer_applied": "interrupt" if interrupt
                else "next_step_boundary",
                "proposal_id": proposal_id}

    def dismiss_steer(self, jid, proposal_id):
        self.calls.append(("dismiss_steer", jid, proposal_id))
        if not proposal_id:
            raise ValueError("proposal_id is required")
        return {"id": jid, "status": "running"}

    def interrupt(self, jid, redirect=None):
        self.calls.append(("interrupt", jid, redirect))
        return {"id": jid, "status": "paused",
                "interrupt": {"settled_at": 1.0, "phase": "test"}}

    def answer_clarification(self, jid, answers=None, skip=False):
        self.calls.append(("answer_clarification", jid, answers, skip))
        return {"id": jid, "status": "queued", "worker_active": True}

    def approvals(self, job_id=None):
        self.calls.append(("approvals", job_id))
        return list(self.approvals_data)

    def decide_approval(self, aid, decision, note=None):
        self.calls.append(("decide_approval", aid, decision, note))
        if decision not in ("approve", "deny", "approved", "denied"):
            raise ValueError("decision must be approve or deny")
        for entry in self.approvals_data:
            if entry["id"] == aid:
                entry["status"] = "approved" if decision in (
                    "approve", "approved") else "denied"
                return dict(entry)
        raise FileNotFoundError("unknown approval")

    def artifacts(self, jid):
        self.calls.append(("artifacts", jid))
        return [{"id": "art1", "name": "out.md", "size": 5}]

    def artifact_path(self, jid, aid):
        self.calls.append(("artifact_path", jid, aid))
        if aid.startswith(".") or "/" in aid or "\\" in aid:
            raise ValueError("Invalid artifact ID")
        raise FileNotFoundError("unknown artifact")

    def verify(self, jid):
        self.calls.append(("verify", jid))
        return {"job_id": jid, "status": "unknown", "verified": False,
                "regula": {"ok": True, "height": 0, "error": ""},
                "receipts": None}

    def workspace_file(self, jid, path):
        self.calls.append(("workspace_file", jid, path))
        if ".." in (path or ""):
            raise ValueError("path escapes workspace")
        return {"path": path, "size": 3, "content": "abc"}

    def save_workspace_file(self, jid, path, content):
        self.calls.append(("save_workspace_file", jid, path, content))
        if ".." in (path or ""):
            raise ValueError("path escapes workspace")
        return {"path": path, "size": len(content or ""), "sha256": "x"}

    def list_workspace_dir(self, jid, path=""):
        self.calls.append(("list_workspace_dir", jid, path))
        if ".." in (path or ""):
            raise ValueError("path escapes workspace")
        if path == "missing":
            raise FileNotFoundError("no such folder")
        return {"path": path or "", "parent": None,
                "entries": [{"name": "a.txt", "path": "a.txt",
                             "kind": "file", "size": 3,
                             "modified": 1.0}],
                "truncated": False}

    def workspace_file_raw(self, jid, path):
        self.calls.append(("workspace_file_raw", jid, path))
        if ".." in (path or ""):
            raise ValueError("path escapes workspace")
        if path == "ghost.png":
            raise FileNotFoundError("unknown workspace file")
        kinds = {".png": ("image/png", "image", b"\x89PNG"),
                 ".html": ("text/html", "html", b"<p>hi</p>"),
                 ".svg": ("image/svg+xml", "image", b"<svg/>")}
        ext = "." + (path or "").rpartition(".")[2]
        ctype, kind, data = kinds.get(
            ext, ("text/plain", "text", b"abc"))
        tmp = tempfile.NamedTemporaryFile(
            delete=False, suffix=ext)
        tmp.write(data)
        tmp.close()
        self._raw_tmp = tmp.name
        return Path(tmp.name), ctype, len(data), kind

    def rename_workspace_entry(self, jid, path, new_path):
        self.calls.append(
            ("rename_workspace_entry", jid, path, new_path))
        if ".." in (path or "") or ".." in (new_path or ""):
            raise ValueError("path escapes workspace")
        if new_path == "exists.txt":
            raise RuntimeError("destination already exists")
        return {"path": new_path, "kind": "file"}

    def delete_workspace_entry(self, jid, path):
        self.calls.append(("delete_workspace_entry", jid, path))
        if ".." in (path or ""):
            raise ValueError("path escapes workspace")
        if path == "ghost.txt":
            raise FileNotFoundError("no such entry")
        return {"path": path, "kind": "file", "files": 1, "bytes": 3}

    def create_workspace_entry(self, jid, path, kind, content=""):
        self.calls.append(
            ("create_workspace_entry", jid, path, kind, content))
        if ".." in (path or ""):
            raise ValueError("path escapes workspace")
        if kind not in ("file", "dir"):
            raise ValueError("kind must be file or dir")
        if path == "exists.txt":
            raise RuntimeError("already exists")
        return {"path": path, "kind": kind,
                "size": len(content or "") if kind == "file" else None}

    def upload_workspace_file(self, jid, dir_path, name, data,
                              overwrite=False):
        self.calls.append(("upload_workspace_file", jid, dir_path,
                           name, len(data or b""), overwrite))
        if ".." in (name or "") or "/" in (name or ""):
            raise ValueError("invalid file name")
        if name == "exists.txt" and not overwrite:
            raise RuntimeError("already exists")
        return {"path": name, "size": len(data or b""),
                "sha256": "y"}

    def telemetry(self, job_id=None):
        self.calls.append(("telemetry", job_id))
        return {
            "job_id": job_id, "status": "running",
            "gpu": {"available": False, "name": None, "util_pct": None,
                    "vram_used_mb": None, "vram_total_mb": None},
            "memory": {"available": True, "total_mb": 1024,
                       "used_mb": 512, "free_mb": 512},
            "engine": {"provider": "local", "model": "m",
                       "profile": "local", "route": "LOCAL"},
            "context": {"used": None, "limit": 32768, "util_pct": None,
                        "retrieved_excerpts": None,
                        "retrieved_bytes": None, "compactions": None,
                        "verified_completions": None,
                        "tokens_per_verified_completion": None},
            "usage": {"total_tokens": None, "calls": 0, "max_calls": 12},
            "cost": {"amount": None, "currency": None, "priced": False},
            "heartbeat": {"at": None, "age_s": None, "active": False,
                          "lease_expires_at": None,
                          "worker_active": False},
        }


class EngineeringWebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_env = os.environ.get("HUB_DATA_DIR")
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["HUB_DATA_DIR"] = cls.tmp.name
        ensure_identity(cls.tmp.name)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()
        cls.server = ThreadingHTTPServer(("127.0.0.1", cls.port), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        web_mod._engineering_bridge_factory = None
        web_mod._eng_bridges.clear()
        if cls._old_env is None:
            os.environ.pop("HUB_DATA_DIR", None)
        else:
            os.environ["HUB_DATA_DIR"] = cls._old_env
        cls.tmp.cleanup()

    def setUp(self):
        self.fake = FakeBridge()
        web_mod._engineering_bridge_factory = lambda: self.fake

    def tearDown(self):
        web_mod._engineering_bridge_factory = None

    def _request(self, method, path, payload=None, headers=None):
        data = json.dumps(payload).encode("utf-8") \
            if payload is not None else None
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), data=data,
            headers={"Content-Type": "application/json",
                     **(headers or {})}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, raw, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def _get_json(self, path):
        status, raw, _h = self._request("GET", path)
        return status, json.loads(raw.decode("utf-8"))

    def _post_json(self, path, payload, headers=None):
        status, raw, _h = self._request("POST", path, payload, headers)
        return status, json.loads(raw.decode("utf-8"))

    # ---- routes -------------------------------------------------------

    def test_profiles_and_jobs(self):
        status, body = self._get_json("/api/engineering/profiles")
        self.assertEqual(status, 200)
        self.assertEqual(body["profiles"][0]["name"], "local")
        self.assertNotIn("key_env", json.dumps(body))
        status, body = self._get_json("/api/engineering/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(body["jobs"][0]["id"], JOB_ID)

    def test_create_job_rejects_agent_supplied_endpoint(self):
        # Unknown create fields are rejected loudly (400 naming
        # the field), never silently ignored: an agent-supplied
        # endpoint/key/permission field must not reach the bridge,
        # and a typo'd field must not yield an unverifiable job.
        status, body = self._post_json("/api/engineering/jobs", {
            "goal": "audit the tablet", "profile": "local",
            "base": "https://evil.example/v1", "key_env": "SECRET",
            "api_key": "sk-nope", "allow_host": True,
        })
        self.assertEqual(status, 400)
        self.assertIn("unknown field", body["error"])
        self.assertFalse([c for c in self.fake.calls
                          if c[0] == "start"])
        self.assertNotIn("evil.example", json.dumps(self.fake.calls))

    def test_create_job_unknown_field_named(self):
        # The E2E footgun: `criteria` instead of
        # `acceptance_criteria` silently produced a job that
        # could never verify.
        status, body = self._post_json("/api/engineering/jobs", {
            "goal": "fix the tests", "profile": "local",
            "criteria": ["file:out.txt"],
        })
        self.assertEqual(status, 400)
        self.assertIn("criteria", body["error"])
        self.assertFalse([c for c in self.fake.calls
                          if c[0] == "start"])

    def test_create_job_validation(self):
        status, _ = self._post_json("/api/engineering/jobs",
                                    {"goal": "", "profile": "local"})
        self.assertEqual(status, 400)
        status, _ = self._post_json("/api/engineering/jobs",
                                    {"goal": "x", "profile": "nope"})
        self.assertEqual(status, 400)

    def test_create_job_budget_preset_forwarded(self):
        status, _ = self._post_json("/api/engineering/jobs", {
            "goal": "fix the tests", "profile": "local",
            "budget_preset": "deep",
            "budgets": {"max_calls": 90}})
        self.assertEqual(status, 200)
        call = [c for c in self.fake.calls if c[0] == "start"][0]
        self.assertEqual(call[5], "deep")
        self.assertEqual(call[6], {"max_calls": 90})
        # Clarification defaults on; an explicit false opts out.
        self.assertIs(call[7], True)
        status, _ = self._post_json("/api/engineering/jobs", {
            "goal": "fix the tests", "profile": "local",
            "clarify": False})
        self.assertEqual(status, 200)
        call = [c for c in self.fake.calls if c[0] == "start"][-1]
        self.assertIs(call[7], False)
        status, _ = self._post_json("/api/engineering/jobs", {
            "goal": "fix the tests", "profile": "local",
            "budget_preset": "unlimited"})
        self.assertEqual(status, 400)

    def test_provider_routes(self):
        status, body = self._get_json("/api/engineering/providers")
        self.assertEqual(status, 200)
        self.assertEqual(body["providers"][0]["name"], "local")
        status, body = self._post_json("/api/engineering/providers", {
            "name": "ollama", "kind": "ollama",
            "base": "http://127.0.0.1:11434/v1",
            "model": "qwen2.5-coder:1.5b"})
        self.assertEqual(status, 200)
        status, body = self._post_json(
            "/api/engineering/providers/ollama/test", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["tool_calling"], "verified")
        status, body = self._post_json(
            "/api/engineering/providers/ollama/priority",
            {"priority": 5})
        self.assertEqual(status, 200)
        status, body = self._post_json(
            "/api/engineering/providers/ollama/delete", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["deleted"], "ollama")

    def test_budgets_and_inference_routes(self):
        status, body = self._get_json("/api/engineering/budgets")
        self.assertEqual(status, 200)
        self.assertIn("standard", body["presets"])
        status, body = self._get_json("/api/engineering/inference")
        self.assertEqual(status, 200)
        self.assertIn("available", body)

    def test_propose_criteria_route(self):
        status, body = self._post_json(
            "/api/engineering/propose-criteria",
            {"goal": "fix the failing tests and write a report"})
        self.assertEqual(status, 200)
        criteria = [p["criterion"] for p in body["proposals"]]
        self.assertIn("receipt", criteria)
        status, _ = self._post_json(
            "/api/engineering/propose-criteria", {"goal": ""})
        self.assertEqual(status, 400)

    def test_authorize_more_terminal_switch_routes(self):
        status, body = self._post_json(
            "/api/engineering/jobs/%s/authorize-more" % JOB_ID,
            {"extra": {"max_calls": 20}})
        self.assertEqual(status, 200)
        self.assertEqual(body["authorized"], {"max_calls": 20})
        status, body = self._post_json(
            "/api/engineering/jobs/%s/terminal" % JOB_ID,
            {"command": "ls -la"})
        self.assertEqual(status, 200)
        self.assertEqual(body["actor"], "operator")
        status, body = self._post_json(
            "/api/engineering/jobs/%s/switch-model" % JOB_ID,
            {"provider": "reasoner"})
        self.assertEqual(status, 200)
        self.assertEqual(body["provider"], "reasoner")
        status, body = self._post_json(
            "/api/engineering/jobs/%s/review" % JOB_ID, {})
        self.assertEqual(status, 200)
        self.assertTrue(body["advisory_only"])
        self.assertFalse(body["verified"])

    def test_status_unknown_and_invalid(self):
        status, _ = self._get_json("/api/engineering/jobs/" + "b" * 32)
        self.assertEqual(status, 404)
        status, body = self._get_json("/api/engineering/jobs/" + JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "running")

    def test_events_after_param(self):
        status, body = self._get_json(
            "/api/engineering/jobs/%s/events?after=4" % JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(body["next_seq"], 5)
        status, _ = self._get_json(
            "/api/engineering/jobs/%s/events?after=abc" % JOB_ID)
        self.assertEqual(status, 400)

    def test_control_conflict_and_ok(self):
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/resume" % JOB_ID, {})
        self.assertEqual(status, 409)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/pause" % JOB_ID, {})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "paused")
        status, body = self._post_json(
            "/api/engineering/jobs/%s/cancel" % JOB_ID, {})
        self.assertEqual(body["status"], "cancelled")

    def test_steer(self):
        status, body = self._post_json(
            "/api/engineering/jobs/%s/steer" % JOB_ID,
            {"message": "check partitions"})
        self.assertEqual(status, 200)
        self.assertTrue(body["steer_queued"])
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/steer" % JOB_ID, {})
        self.assertEqual(status, 400)

    def test_chat_routes(self):
        status, body = self._post_json(
            "/api/engineering/jobs/%s/chat" % JOB_ID,
            {"message": "what failed?"})
        self.assertEqual(status, 200)
        self.assertTrue(body["citations"])
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/chat" % JOB_ID, {})
        self.assertEqual(status, 400)
        status, body = self._get_json(
            "/api/engineering/jobs/%s/chat" % JOB_ID)
        self.assertEqual(status, 200)
        self.assertIn("entries", body)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/chat/confirm-steer" % JOB_ID,
            {"proposal_id": "p1", "interrupt": True})
        self.assertEqual(status, 200)
        self.assertEqual(body["steer_applied"], "interrupt")
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/chat/confirm-steer" % JOB_ID, {})
        self.assertEqual(status, 400)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/chat/dismiss-steer" % JOB_ID,
            {"proposal_id": "p1"})
        self.assertEqual(status, 200)

    def test_interrupt_and_clarify_routes(self):
        status, body = self._post_json(
            "/api/engineering/jobs/%s/interrupt" % JOB_ID,
            {"redirect": "try the other approach"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "paused")
        self.assertIn(("interrupt", JOB_ID, "try the other approach"),
                      self.fake.calls)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/clarify" % JOB_ID,
            {"answers": {"q1": "runtime.py"}})
        self.assertEqual(status, 200)
        self.assertIn(("answer_clarification", JOB_ID,
                       {"q1": "runtime.py"}, False), self.fake.calls)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/clarify" % JOB_ID,
            {"skip": True})
        self.assertEqual(status, 200)
        self.assertIn(("answer_clarification", JOB_ID, None, True),
                      self.fake.calls)

    def test_chat_cross_origin_denied(self):
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/chat" % JOB_ID,
            {"message": "what failed?"},
            headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/interrupt" % JOB_ID, {},
            headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_approvals_and_decision(self):
        status, body = self._get_json(
            "/api/engineering/approvals?job=" + JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(body["approvals"][0]["action"],
                         "run build command: make all")
        status, body = self._post_json(
            "/api/engineering/approvals/appr1/decision",
            {"decision": "approve"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "approved")
        status, _ = self._post_json(
            "/api/engineering/approvals/appr1/decision",
            {"decision": "maybe"})
        self.assertEqual(status, 400)
        status, _ = self._post_json(
            "/api/engineering/approvals/nope9/decision",
            {"decision": "deny"})
        self.assertEqual(status, 404)

    def test_telemetry_unknowns_preserved(self):
        status, body = self._get_json(
            "/api/engineering/telemetry?job=" + JOB_ID)
        self.assertEqual(status, 200)
        self.assertIsNone(body["gpu"]["util_pct"])
        self.assertIsNone(body["cost"]["amount"])
        self.assertIsNone(
            body["context"]["tokens_per_verified_completion"])
        self.assertEqual(body["engine"]["route"], "LOCAL")

    def test_verify_route(self):
        status, body = self._get_json(
            "/api/engineering/jobs/%s/verify" % JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "unknown")
        self.assertFalse(body["verified"])

    def test_workspace_file_routes(self):
        status, body = self._get_json(
            "/api/engineering/jobs/%s/file?path=notes%%2Foperator.md"
            % JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(body["content"], "abc")
        status, body = self._post_json(
            "/api/engineering/jobs/%s/file" % JOB_ID,
            {"path": "notes/operator.md", "content": "updated"})
        self.assertEqual(status, 200)
        self.assertEqual(body["size"], len("updated"))
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/file" % JOB_ID,
            {"path": "../escape.txt", "content": "x"})
        self.assertEqual(status, 400)

    def test_file_browser_routes(self):
        status, body = self._get_json(
            "/api/engineering/jobs/%s/files" % JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(body["entries"][0]["name"], "a.txt")
        status, _ = self._get_json(
            "/api/engineering/jobs/%s/files?path=..%%2F" % JOB_ID)
        self.assertEqual(status, 400)
        status, _ = self._get_json(
            "/api/engineering/jobs/%s/files?path=missing" % JOB_ID)
        self.assertEqual(status, 404)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/files/rename" % JOB_ID,
            {"path": "a.txt", "new_path": "sub/b.txt"})
        self.assertEqual(status, 200)
        self.assertEqual(body["path"], "sub/b.txt")
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/files/rename" % JOB_ID,
            {"path": "a.txt", "new_path": "exists.txt"})
        self.assertEqual(status, 409)
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/files/rename" % JOB_ID,
            {"path": "a.txt", "new_path": "../escape.txt"})
        self.assertEqual(status, 400)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/files/delete" % JOB_ID,
            {"path": "a.txt"})
        self.assertEqual(status, 200)
        self.assertEqual(body["files"], 1)
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/files/delete" % JOB_ID,
            {"path": "ghost.txt"})
        self.assertEqual(status, 404)
        status, body = self._post_json(
            "/api/engineering/jobs/%s/files/create" % JOB_ID,
            {"path": "newdir", "kind": "dir"})
        self.assertEqual(status, 200)
        self.assertEqual(body["kind"], "dir")
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/files/create" % JOB_ID,
            {"path": "x.txt", "kind": "socket"})
        self.assertEqual(status, 400)

    def test_file_raw_route(self):
        status, raw, headers = self._request(
            "GET", "/api/engineering/jobs/%s/files/raw?path=pic.png"
            % JOB_ID)
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"\x89PNG")
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertEqual(headers.get("X-Content-Type-Options"),
                         "nosniff")
        status, _raw, headers = self._request(
            "GET",
            "/api/engineering/jobs/%s/files/raw?path=page.html"
            % JOB_ID)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertEqual(headers.get("Content-Security-Policy"),
                         "sandbox allow-scripts")
        status, _raw, headers = self._request(
            "GET",
            "/api/engineering/jobs/%s/files/raw?path=doc.svg"
            % JOB_ID)
        self.assertEqual(headers.get("Content-Security-Policy"),
                         "sandbox")
        status, _raw, headers = self._request(
            "GET",
            "/api/engineering/jobs/%s/files/raw?path=pic.png"
            "&download=1" % JOB_ID)
        self.assertIn("attachment",
                      headers.get("Content-Disposition", ""))
        status, _ = self._get_json(
            "/api/engineering/jobs/%s/files/raw?path=ghost.png"
            % JOB_ID)
        self.assertEqual(status, 404)
        status, _ = self._get_json(
            "/api/engineering/jobs/%s/files/raw?path=..%%2Fsecret"
            % JOB_ID)
        self.assertEqual(status, 400)

    def _upload(self, query, data, headers=None):
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/engineering/jobs/%s/files/upload?%s"
            % (self.port, JOB_ID, query), data=data,
            headers={"Content-Type": "application/octet-stream",
                     **(headers or {})}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_upload_route(self):
        status, body = self._upload("name=up.bin", b"\x01\x02\x03")
        self.assertEqual(status, 200)
        self.assertEqual(body["size"], 3)
        call = [c for c in self.fake.calls
                if c[0] == "upload_workspace_file"][-1]
        self.assertEqual(call[3:6], ("up.bin", 3, False))
        status, _ = self._upload("name=exists.txt", b"x")
        self.assertEqual(status, 409)
        status, _ = self._upload("name=exists.txt&overwrite=1", b"x")
        self.assertEqual(status, 200)
        status, _ = self._upload("name=..%2Fevil.txt", b"x")
        self.assertEqual(status, 400)
        status, _ = self._upload(
            "name=up.bin", b"x",
            headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_upload_oversized_rejected_by_header(self):
        # Header-only probe: the route must 413 on Content-Length
        # before reading the body.
        sock = socket.create_connection(("127.0.0.1", self.port),
                                        timeout=10)
        try:
            sock.sendall(
                ("POST /api/engineering/jobs/%s/files/upload"
                 "?name=big.bin HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                 "Content-Length: %d\r\nConnection: close\r\n\r\n"
                 % (JOB_ID, 8 * 1024 * 1024 + 1)).encode("ascii"))
            response = sock.recv(4096).decode("latin-1")
        finally:
            sock.close()
        self.assertIn("413", response.splitlines()[0])

    def test_unknown_engineering_route_404(self):
        status, _ = self._get_json("/api/engineering/nope")
        self.assertEqual(status, 404)
        status, _ = self._post_json("/api/engineering/nope", {})
        self.assertEqual(status, 404)

    # ---- guards ---------------------------------------------------------

    def test_cross_origin_post_denied(self):
        status, body = self._post_json(
            "/api/engineering/jobs",
            {"goal": "x", "profile": "local"},
            headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertFalse(any(c[0] == "start" for c in self.fake.calls))
        status, _ = self._post_json(
            "/api/engineering/jobs/%s/cancel" % JOB_ID, {},
            headers={"Referer": "https://evil.example/page"})
        self.assertEqual(status, 403)

    def test_same_origin_and_loopback_post_allowed(self):
        status, _ = self._post_json(
            "/api/engineering/jobs",
            {"goal": "x", "profile": "local"},
            headers={"Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(status, 200)
        status, _ = self._post_json(
            "/api/engineering/jobs",
            {"goal": "x", "profile": "local"},
            headers={"Origin": "http://localhost:9999"})
        self.assertEqual(status, 200)

    def test_oversized_body_rejected(self):
        status, _ = self._post_json(
            "/api/engineering/jobs",
            {"goal": "x" * 70000, "profile": "local"})
        self.assertEqual(status, 413)

    def test_artifact_traversal_denied(self):
        status, _raw, _h = self._request(
            "GET", "/api/engineering/jobs/%s/artifacts/..%%2fjob.json"
            % JOB_ID)
        self.assertIn(status, (400, 404))
        status, _raw, _h = self._request(
            "GET", "/api/engineering/jobs/%s/artifacts/%%2e%%2e" % JOB_ID)
        self.assertIn(status, (400, 404))

    # ---- real bridge end-to-end -------------------------------------------

    def test_real_bridge_roundtrip(self):
        bridge = ConsoleBridge(
            Path(self.tmp.name) / "autonomy",
            {"local": Profile("http://127.0.0.1:8080/v1", "mock",
                              provider="local")},
            self.tmp.name, data_dir=self.tmp.name)
        web_mod._engineering_bridge_factory = lambda: bridge
        with patch("hub.console_bridge.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = None
            status, body = self._post_json("/api/engineering/jobs", {
                "goal": "audit", "profile": "local",
                "acceptance_criteria": ["report exists"],
            })
            self.assertEqual(status, 200)
            jid = body["id"]
            self.assertTrue(body["worker_active"])
            self.assertFalse(popen.call_args.kwargs["shell"])
            status, body = self._get_json("/api/engineering/jobs/" + jid)
            self.assertEqual(status, 200)
            self.assertEqual(body["acceptance_criteria"],
                             [{"type": "text_contains",
                               "text": "report exists"}])
            status, body = self._get_json(
                "/api/engineering/jobs/%s/events?after=0" % jid)
            self.assertEqual(status, 200)
            self.assertIn("next_seq", body)
            report = bridge._workspace_dir(jid) / "artifacts" / "out.md"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("findings\n", encoding="utf-8")
            status, body = self._get_json(
                "/api/engineering/jobs/%s/artifacts" % jid)
            self.assertEqual(status, 200)
            aid = body["artifacts"][0]["id"]
            status, raw, headers = self._request(
                "GET", "/api/engineering/jobs/%s/artifacts/%s"
                % (jid, aid))
            self.assertEqual(status, 200)
            self.assertEqual(raw, b"findings\n")
            self.assertIn("attachment",
                          headers.get("Content-Disposition", ""))
            popen.return_value.poll.side_effect = [None, None, -15, -15]
            status, body = self._post_json(
                "/api/engineering/jobs/%s/cancel" % jid, {})
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "cancelled")

    def test_operator_profiles_from_env_only(self):
        with patch.dict(os.environ,
                        {"OPENROUTER_API_KEY": "sk-test-value",
                         "CETI_AMD_BASE": "https://amd.example.test/v1"},
                        clear=False):
            profiles = web_mod._engineering_profiles()
        self.assertIn("local", profiles)
        self.assertIn("openrouter", profiles)
        self.assertIn("amd", profiles)
        self.assertNotIn("nvidia", profiles)
        bridge = ConsoleBridge(
            Path(self.tmp.name) / "autonomy2", profiles, ROOT)
        public = json.dumps(bridge.profiles_public())
        self.assertNotIn("sk-test-value", public)
        self.assertNotIn("key_env", public)
        local = [p for p in bridge.profiles_public()
                 if p["name"] == "local"][0]
        self.assertTrue(local["base"].startswith("http://127.0.0.1:"))

    def test_old_code_agent_route_preserved(self):
        status, body = self._get_json("/api/code/agent/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "unknown job")


class ConsoleUiStaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = Path(ROOT, "hub", "web_ui.html").read_text(
            encoding="utf-8")

    def test_console_tab_and_default(self):
        self.assertIn('data-tab="console"', self.html)
        # Both menu entries (top menu + drawer) carry Jero's label.
        self.assertEqual(self.html.count(">code</button>"), 2)
        self.assertNotIn("CETI code console", self.html)
        self.assertNotIn(">CETI code</button>", self.html)
        # The legacy code-agent drawer entry is disambiguated.
        self.assertIn(">Code agent</button>", self.html)
        self.assertNotIn(">Code</button>", self.html)
        # Top menu order: Chat, then code, then the rest.
        chat_btn = self.html.index(
            '<button class="view-tab" data-tab="chat"')
        code_btn = self.html.index(
            '<button class="view-tab" data-tab="console"')
        system_btn = self.html.index(
            '<button class="view-tab" data-tab="system"')
        self.assertLess(chat_btn, code_btn)
        self.assertLess(code_btn, system_btn)
        self.assertIn("const VIEWS=['console'", self.html)
        self.assertIn("ceti_last_tab", self.html)
        # Fresh loads land on Chat; the last-tab memory still applies.
        self.assertIn("var _initialTab='chat'", self.html)
        self.assertIn('id="view-console"', self.html)

    def test_capabilities_and_schedules_ui(self):
        for marker in ("CAPABILITIES", "engCaps", "engLoadCapabilities",
                       "engInstallCapability", "/capabilities/install",
                       "SCHEDULES", "engSchedules", "engLoadSchedules",
                       "engCreateSchedule", "/schedules",
                       "capability:name"):
            self.assertIn(marker, self.html, marker)

    def test_old_tabs_still_exist(self):
        for tab in ("chat", "system", "node", "debug", "research",
                    "stories", "ezines", "code", "search", "memory",
                    "samples", "models", "settings"):
            self.assertIn("'%s'" % tab, self.html, tab)
            self.assertIn('id="view-%s"' % tab, self.html, tab)
        self.assertIn('data-tab="chat"', self.html)
        self.assertIn('data-tab="system"', self.html)

    def test_four_panels_and_header_strip(self):
        for marker in ("CETI-NODE // AUTONOMOUS CODE CONSOLE", "MYA-04",
                       "engHGPU", "engHEngine", "engHCtx", "engHRegula",
                       "engHMemory", "engHHeart",
                       "eng-left", "eng-centre", "eng-bottom",
                       "eng-right", "MYA ENGINEERING SESSION",
                       "Enter mission or terminal instruction...",
                       "TERMINAL", "ARTIFACTS", "TELEMETRY",
                       "APPROVALS", "engTokPerVerified",
                       "engExcerpts", "engCompactions",
                       "engCriteria", "contains:path:text",
                       "engSaveFile", "Save editor file"):
            self.assertIn(marker, self.html, marker)

    def test_console_controls_and_routes(self):
        for marker in ("engStart", "engPause", "engResume", "engCancel",
                       "engSteer", "engLoad", "engVerify", "engEditor",
                       "engDiff", "engTasks", "engTools", "engTerm",
                       "engApprovals", "engRegula",
                       "/api/engineering", "/jobs/", "/events?after=",
                       "/approvals", "/artifacts/", "/verify",
                       "/telemetry", "/file?path=", "acceptance_criteria"):
            self.assertIn(marker, self.html, marker)

    def test_conversational_layer_markers(self):
        for marker in ("Jobs queue", "Talk to this job", "engChat",
                       "engChatSend", "engInterrupt", "engClarify",
                       "Queue mission", "/chat", "/interrupt",
                       "/clarify", "confirm-steer", "dismiss-steer",
                       "engChatQuick", "engRenderProposals",
                       "engRenderClarify", "Just proceed",
                       "Interrupt & apply"):
            self.assertIn(marker, self.html, marker)

    def test_refusal_renders_without_citation_warning(self):
        # The instructed refusal is a clean, intentional answer:
        # the no-citations warning is suppressed for it, but an
        # answer whose invented citations were dropped keeps it.
        self.assertIn("No citations — treat with care.", self.html)
        self.assertIn(
            "const refusal = out.refusal ||", self.html)
        self.assertIn(
            "if(!(refusal && !(out.invalid_citations>0)))",
            self.html)
        self.assertIn("refusal:!!d.refusal", self.html)
        self.assertIn(
            "invalid_citations:d.invalid_citations||0", self.html)

    def test_file_browser_markers(self):
        for marker in ("Workspace files", "engFbCrumbs", "engFbList",
                       "engFbPanel", "engFbOpen", "engFbRename",
                       "engFbDelete", "engFbNewFile", "engFbNewFolder",
                       "engFbUpload", "engFbDownload", "engFbRefresh",
                       "engMdView", "engImgView", "engHtmlPreview",
                       "engBinView", "engViewToggle",
                       'sandbox="allow-scripts"',
                       "/files/raw", "/files/rename", "/files/delete",
                       "/files/create", "/files/upload",
                       "markdown_html", "data-fb-open",
                       "Delete permanently"):
            self.assertIn(marker, self.html, marker)
        # The markdown pane is the one console surface fed by
        # innerHTML, and only from the server-sanitized field.
        console_js = self.html.split(
            "// ---------- code console ----------")[1].split(
            "// ---------- Init ----------")[0]
        self.assertIn("engMdView.innerHTML", console_js)
        self.assertIn("markdown_html", console_js)
        for bad in ("engFbList.innerHTML", "engFbPanel.innerHTML",
                    "engImgView.innerHTML"):
            self.assertNotIn(bad, console_js, bad)

    def test_untrusted_text_rendering(self):
        # Console renderers must not assign job/tool/log content via
        # innerHTML; the only console innerHTML is the escaped editor
        # highlight.
        console_js = self.html.split(
            "// ---------- code console ----------")[1].split(
            "// ---------- Init ----------")[0]
        for bad in ("engTerm.innerHTML", "engConvo.innerHTML",
                    "engDiff.innerHTML", "engTools.innerHTML",
                    "engBuild.innerHTML"):
            self.assertNotIn(bad, console_js, bad)
        self.assertIn("textContent", console_js)
        self.assertIn("escHtml(code)", console_js)
        self.assertIn("engStripAnsi", console_js)

    def test_inline_script_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        scripts = re.findall(r"<script>(.*?)</script>", self.html, re.S)
        self.assertTrue(scripts)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ui.js")
            Path(path).write_text("\n;\n".join(scripts),
                                  encoding="utf-8")
            result = subprocess.run([node, "--check", path],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
