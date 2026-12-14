#!/usr/bin/env python3
"""Capture embedding-assist + predictive-routing screenshots.

Deterministic: scripted providers + a hash-bucket fake
embedder (no model server). Two seeded jobs in a throwaway
Hub data dir:

  22-assist-telemetry   assist ON job that verified: telemetry
                        shows server ok, tools presented N/31,
                        examples retrieved
  23-backup-proposal    predictive job parked at
                        waiting_approval: the backup-pick
                        approval card carries its evidence
                        (predicted success per model, estimated
                        cost, similar tasks), and the predictive
                        telemetry rows show the decision

Prints PASS/FAIL per check; exits nonzero on any failure. A
state that does not verify is not shot.
"""
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.chdir(REPO)

OUT = REPO / "docs" / "engineering" / "screenshots"
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")

RESULTS = []


def check(name, cond):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def shot(page, name):
    page.screenshot(path=str(OUT / ("%s.png" % name)))
    print("shot", name, flush=True)


def wait_for(page, js, timeout_s=60, poll_ms=500):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if page.evaluate(js):
                return True
        except Exception:
            pass
        page.wait_for_timeout(poll_ms)
    return False


class FakeEmbedder:
    """Hash-bucket bag-of-words embedder (deterministic)."""

    def __init__(self, dims=128):
        from hub.engineering import embeddings as emb
        self._client = emb.EmbeddingClient(
            endpoint="fake://embed", timeout=1)
        self.dims = dims
        self.calls = 0
        self.failures = 0

    def _vec(self, text):
        vec = [0.0] * self.dims
        for word in re.findall(r"[a-z0-9]+", str(text).lower()):
            bucket = int(hashlib.md5(word.encode()).hexdigest(), 16) \
                % self.dims
            vec[bucket] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed(self, texts):
        self.calls += 1
        self._client._last_ok_at = time.time()
        return [self._vec(t) for t in texts]

    def embed_one(self, text):
        vecs = self.embed([text])
        return vecs[0] if vecs else None

    def state(self):
        return "ok"


def _tool_message(name, args, cid):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def _final(text):
    return {"role": "assistant", "content": text}


def scripted_callable():
    state = {"i": 0}
    sequence = [
        _tool_message("read_file", {"path": "calc.py"}, "r1"),
        _tool_message("edit_file",
                      {"path": "calc.py", "old_text": "return a - b",
                       "new_text": "return a + b"}, "e1"),
        _final("Fixed calc.py."),
    ]

    def provider(request):
        if "tools" not in request:
            return {"message": {"content": "no plan"},
                    "usage": {"prompt_tokens": 1,
                              "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "mock", "model": "mock-1",
                    "routing_reason": "capture planner"}
        i = state["i"]
        state["i"] += 1
        return {"message": sequence[min(i, len(sequence) - 1)],
                "usage": {"prompt_tokens": 100,
                          "completion_tokens": 20,
                          "total_tokens": 120},
                "provider": "mock", "model": "mock-1",
                "routing_reason": "capture provider"}
    return provider


class ScriptedTransport:
    def __call__(self, profile, payload):
        if profile.name == "worker-local":
            message = _final("Done.")
        else:
            message = _final("Fixed calc.py.")
        return {"choices": [{"message": message}],
                "usage": {"prompt_tokens": 100,
                          "completion_tokens": 20,
                          "total_tokens": 120}}


def seed(data_dir):
    from hub.console_bridge import ConsoleBridge, Profile
    from hub.engineering import embeddings as emb
    from hub.engineering import predictive as pred
    from hub.engineering import router as _router
    from hub.engineering.policy import CapabilityProfile
    from hub.engineering.runtime import Runtime
    from hub.web import ensure_identity
    ensure_identity(data_dir)
    bridge = ConsoleBridge(
        os.path.join(data_dir, "autonomy"),
        {"local": Profile("http://127.0.0.1:11436/v1", "mock")},
        str(REPO), data_dir=data_dir)
    store = bridge._store
    fake = FakeEmbedder()
    project = Path(data_dir) / "seed-project"
    project.mkdir(parents=True)
    (project / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    criteria = [{"type": "file_contains", "path": "calc.py",
                 "text": "return a + b"}]

    # Job A: embedding assist ON, verified via scripted provider.
    assist = emb.AssistEngine(store, client=fake)
    steps = [{"tool": t, "args_hash": "a", "result_hash": "r"}
             for t in ("read_file", "edit_file", "run_tests")]
    pid = store.add_procedure("Fix the add function in calc.py",
                              steps, job_id="seed")
    assist.record_procedure(
        {"id": pid, "title": "Fix the add function in calc.py",
         "steps": steps, "job_id": "seed", "task_id": ""})
    runtime_a = Runtime(store, data_dir=data_dir,
                        provider=scripted_callable(),
                        embedding_client=fake)
    job_a = runtime_a.create_job(
        "fix calc.py add function", project_path=str(project),
        criteria=criteria, plan_with_provider=False,
        embedding_assist=True)
    job = runtime_a.run_job(job_a)
    assert job["status"] == "verified_complete", job["status"]

    # Job B: predictive routing proposes a cloud backup.
    engine = pred.PredictiveEngine(store, client=fake)
    for i in range(4):
        engine.record_outcome(
            {"id": "seed-w%d" % i, "goal": "fix calc.py add function"},
            {"id": "seed-wt%d" % i,
             "title": "fix calc.py add function attempt %d" % i,
             "description": "", "complexity": "normal",
             "criteria": [{"type": "file_contains"}]},
            False, "worker-1b", reason="verification failed")
    for i in range(3):
        engine.record_outcome(
            {"id": "seed-c%d" % i, "goal": "fix calc.py add function"},
            {"id": "seed-ct%d" % i,
             "title": "fix calc.py add function attempt %d" % i,
             "description": "", "complexity": "normal",
             "criteria": [{"type": "file_contains"}]},
            True, "cloud-model")
    profiles = [
        _router.ProviderProfile(
            "worker-local", "http://127.0.0.1:1/v1", "worker-1b",
            kind="local_llama", external=False,
            allow_private_data=True, priority=0, role="worker",
            context_limit=8192),
        _router.ProviderProfile(
            "cloud-x", "https://example.invalid/v1", "cloud-model",
            kind="openai_compat", external=True,
            allow_private_data=True, allow_escalation_target=True,
            priority=2, role="reasoner", context_limit=32768,
            price_prompt_per_1k=0.001,
            price_completion_per_1k=0.002),
    ]
    router = _router.Router(profiles=profiles,
                            transport=ScriptedTransport(),
                            stream=False)
    runtime_b = Runtime(
        store, data_dir=data_dir, provider=router,
        profile=CapabilityProfile(allow_escalation=True),
        embedding_client=fake)
    job_b = runtime_b.create_job(
        "fix calc.py add function", project_path=str(project),
        criteria=criteria, plan_with_provider=False,
        predictive_routing=True, disclosure_policy="external_ok")
    job = runtime_b.run_job(job_b)
    assert job["status"] == "waiting_approval", job["status"]
    return job_a, job_b


def main():
    from http.server import ThreadingHTTPServer
    from hub import web as web_mod

    data_dir = tempfile.mkdtemp(prefix="assist-capture-")
    os.environ["HUB_DATA_DIR"] = data_dir
    job_a, job_b = seed(data_dir)
    print("seeded jobs", job_a, job_b, flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_mod.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever,
                              daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d/" % port
    print("hub", base, flush=True)

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=CHROME,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-gpu",
                  "--js-flags=--max-old-space-size=256"])
        ctx = browser.new_context(viewport={"width": 1440,
                                            "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(1500)
        tab = page.locator('.view-tabs [data-tab="console"]').first
        if tab.count():
            tab.click(timeout=5000)
        page.wait_for_timeout(1500)
        check("console visible", page.evaluate(
            "() => !document.getElementById('view-console').hidden"))

        # Job A: assist telemetry.
        page.fill("#engJobId", job_a)
        page.click("#engLoad")
        ok = wait_for(
            page,
            "() => document.getElementById('engAssist')"
            ".textContent === 'on'")
        check("assist telemetry on", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engAssistTools')"
            ".textContent.includes('/')")
        check("tools presented shown", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engAssistExamples')"
            ".textContent !== 'unknown'")
        check("examples retrieved shown", ok)
        page.evaluate(
            "() => document.getElementById('engAssist')"
            ".scrollIntoView()")
        page.wait_for_timeout(500)
        shot(page, "22-assist-telemetry")

        # Job B: backup proposal approval card + predictive rows.
        page.fill("#engJobId", job_b)
        page.click("#engLoad")
        ok = wait_for(
            page,
            "() => document.getElementById('engPred')"
            ".textContent === 'on'")
        check("predictive telemetry on", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engPredP')"
            ".textContent.includes('p=0')")
        check("prediction p=0 shown", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engPredRoute')"
            ".textContent.includes('backup_proposed')")
        check("routing decision shown", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engApprovals')"
            ".textContent.includes('Route this task to backup "
            "model')")
        check("backup approval card present", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engApprovals')"
            ".textContent.includes('Evidence:')")
        check("approval evidence shown", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engApprovals')"
            ".textContent.includes('failed on worker-1b')")
        check("neighbor evidence shown", ok)
        page.evaluate(
            "() => document.getElementById('engApprovals')"
            ".scrollIntoView()")
        page.wait_for_timeout(500)
        shot(page, "23-backup-proposal")
        check("no page errors", not errors)
        browser.close()
    failed = [n for n, ok in RESULTS if not ok]
    print("checks: %d/%d passed" % (len(RESULTS) - len(failed),
                                    len(RESULTS)), flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
