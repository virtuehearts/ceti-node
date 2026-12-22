#!/usr/bin/env python3
"""Capture the CETI code beta16 release screenshots 28-35.

One Hub session against a throwaway copy of the assisted
measurement's headline ON task store (patched base+LoRA, assist
ON), with the headline task rerun live as a real assisted job
so the receipts and citations in frame are the real measured
run's rerun, not stand-ins.

  28 code tab default view
  29 provider manager after a live connection test
  30 assisted rerun mid-run (tool events + assisted telemetry)
  31 same job verified_complete (criteria green, REGULA verified)
  32 jobs queue (Running / Waiting on you / Queued / Completed)
  33 job chat answer with citation chips
  34 file browser, markdown rendered GitHub-style
  35 QEMU guest gcc compile+run (network: none)

Sequencing: waits for sys_measure (label lora-patched) to
finish AND the assisted tool-usage suite cross-check
(lora-patched-assisted-*.json, summary.tasks_total == 12)
before starting its own llama server on :11480 (the suite
uses that port first). Polls sparsely (sleep 300) and writes
interim state to /tmp/release-shots-state.md after each check.

Run with the preview venv python (Playwright):
  ~/workspace/venvs/preview/bin/python \
      scripts/capture_release_shots.py

Prints PASS/FAIL per check; a state that does not verify is
not shot. Shot list: docs/engineering/RELEASE-SHOTS.md.
"""
import glob
import json
import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "benchmarks", "tool-usage"))
sys.path.insert(0, os.path.expanduser("~/workspace/tool-lora-3b/test20"))

DATA = "/tmp/release-shot-data"
AUTONOMY = os.path.join(DATA, "autonomy")
OUT = os.path.join(REPO, "docs", "engineering", "screenshots")
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")
# Memory-slim Chromium: the box runs two llama servers plus
# the embed server during the UI batch; a stock renderer
# OOM-crashed under that pressure (2026-12-16).
CHROME_ARGS = ["--no-sandbox", "--disable-dev-shm-usage",
               "--disable-gpu", "--disable-extensions",
               "--disable-background-networking", "--disable-sync",
               "--mute-audio", "--no-first-run",
               "--js-flags=--max-old-space-size=256"]
SERVER_PORT = 11480
HUB_PORT = 8891
RESULTS = os.path.join(REPO, "benchmarks", "tool-usage", "results")
SYS_JSON = os.path.join(RESULTS, "assisted-lora-patched.json")


def latest_sys_json():
    """Newest assisted iteration results file (i5, i6, ...)."""
    cands = sorted(
        glob.glob(os.path.join(RESULTS, "assisted-lora-patched-i*.json")),
        key=os.path.getmtime)
    return cands[-1] if cands else SYS_JSON


SUITE_GLOB = os.path.join(RESULTS, "lora-patched-assisted-*.json")
SUITE_LOG = os.path.join(RESULTS, "suite-assisted-lora.log")
STATE_PATH = "/tmp/release-shots-state.md"
LLAMA = os.path.expanduser("~/workspace/bin/llama-safe/llama-server")
MODEL_GGUF = os.path.expanduser(
    "~/workspace/models/gguf/sysm-lora-model.gguf")
LORA_GGUF = os.path.expanduser(
    "~/workspace/models/gguf/sysm-lora-adapter.gguf")

CHECKS = []
SUMMARY = {"shots": {}, "seeded": [], "attempts": []}


def log(*a):
    print("[release-shots]", *a, flush=True)


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + ((" :: " + str(detail)[:300]) if detail else ""),
          flush=True)
    return bool(cond)


def write_state(text):
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            fh.write("# Release shots 28-35 state\n%s\n" % text)
    except OSError:
        pass


def tail(path, n=4):
    try:
        out = subprocess.run(["tail", "-n", str(n), path],
                             capture_output=True, text=True,
                             timeout=10)
        return (out.stdout or "").strip()
    except Exception:
        return ""


def proc_running(pattern):
    try:
        out = subprocess.run(["pgrep", "-f", pattern],
                             capture_output=True, text=True,
                             timeout=10)
        return bool((out.stdout or "").split())
    except Exception:
        return False


def http_json(url, payload=None, timeout=30):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def http_ok(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


# ---------------------------------------------------------------- wait

def sys_measure_done():
    if proc_running("[s]ys_measure.py.*lora-patched"):
        return False, "sys_measure still running"
    try:
        with open(latest_sys_json(), encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception as e:
        return False, "assisted results unreadable: %s" % e
    summ = d.get("summary") or {}
    if "on" in summ and "off" in summ:
        return True, "summary on=%s off=%s" % (
            summ["on"].get("passed"), summ["off"].get("passed"))
    rows = {k: len(v) for k, v in (d.get("conditions") or {}).items()}
    return False, "summary incomplete, rows=%s" % rows


def suite_done():
    if proc_running("[r]un_tool_usage.py.*--port 11480"):
        return False, "suite run_tool_usage still on :11480"
    for path in sorted(glob.glob(SUITE_GLOB)):
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        if (d.get("summary") or {}).get("tasks_total") == 12:
            return True, "%s tasks_total=12 passed=%s" % (
                os.path.basename(path),
                d["summary"].get("tasks_passed"))
    log_tail = tail(SUITE_LOG, 3)
    if "exit" in log_tail.lower() and "waiting" not in log_tail.lower():
        return True, "suite log exit marker: %s" % log_tail[:200]
    return False, "suite result pending; log tail: %s" % log_tail[:200]


def wait_for_measurements():
    while True:
        ok_sys, why_sys = sys_measure_done()
        ok_suite, why_suite = (False, "sys_measure not done yet")
        if ok_sys:
            ok_suite, why_suite = suite_done()
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        write_state(
            "Check %s: sys_measure %s (%s); suite %s (%s). %s" % (
                stamp, "DONE" if ok_sys else "waiting", why_sys,
                "DONE" if ok_suite else "waiting", why_suite,
                "Starting screenshot session." if (ok_sys and ok_suite)
                else "Waiting (sleep 300)."))
        log("wait check: sys=%s (%s) suite=%s (%s)"
            % (ok_sys, why_sys, ok_suite, why_suite))
        if ok_sys and ok_suite:
            return
        time.sleep(300)


# ---------------------------------------------------------------- headline

def pick_headline():
    with open(latest_sys_json(), encoding="utf-8") as fh:
        d = json.load(fh)
    on_rows = (d.get("conditions") or {}).get("on") or []
    saves = d.get("saves") or {}
    cands = []
    for row in on_rows:
        if not row.get("system_pass"):
            continue
        mech = row.get("mechanisms") or {}
        fired = sum(v for k, v in mech.items()
                    if isinstance(v, int) and v > 0)
        if fired <= 0 or (row.get("tool_calls") or 0) < 3:
            continue
        cands.append((row, fired))
    check("headline candidates exist", bool(cands),
          "%d ON system_pass rows with mechanisms+>=3 tools"
          % len(cands))
    if not cands:
        raise SystemExit("no headline candidate in measurement")

    def rank(item):
        row, fired = item
        in_saves = row["id"] in saves
        file_checks = any(
            (c.get("check") or {}).get("type") in
            ("file_exists", "file_contains", "file_contains_any",
             "tests_pass")
            for c in row.get("final_results") or [])
        return (0 if in_saves else 1, 0 if file_checks else 1,
                row.get("wall_seconds") or 1e9)

    cands.sort(key=rank)
    row, fired = cands[0]
    log("headline:", row["id"], row.get("title"),
        "tools=", row.get("tool_calls"), "mechanisms=",
        row.get("mechanisms"), "in_saves=", row["id"] in saves,
        "wall=", row.get("wall_seconds"))
    SUMMARY["headline"] = {
        "id": row["id"], "title": row.get("title"),
        "tool_calls": row.get("tool_calls"),
        "mechanisms": row.get("mechanisms"),
        "in_saves": row["id"] in saves,
        "wall_seconds": row.get("wall_seconds"),
        "summary": d.get("summary"), "saves": saves}
    return row


def build_store(headline_id):
    # The headline row comes from latest_sys_json(); its run store
    # lives under runs/<that file's stem>/on/<id> (e.g.
    # assisted-lora-patched-i11-clean), not the original i5 run dir.
    stem = os.path.splitext(os.path.basename(latest_sys_json()))[0]
    candidates = [
        os.path.join(RESULTS, "runs", stem, "on", headline_id),
        os.path.join(RESULTS, "runs", "assisted-lora-patched",
                     "on", headline_id),
    ]
    src = next((c for c in candidates if os.path.isdir(c)),
               candidates[0])
    check("headline store exists", os.path.isdir(src), src)
    shutil.rmtree(DATA, ignore_errors=True)
    os.makedirs(DATA)
    shutil.copytree(src, AUTONOMY)
    # Drop sqlite sidecars from the copy; WAL replays on open.
    for suffix in ("-wal", "-shm"):
        p = os.path.join(AUTONOMY, "jobs.db" + suffix)
        if os.path.exists(p):
            os.remove(p)
    regula_src = os.path.join(AUTONOMY, "regula")
    regula_dst = os.path.join(AUTONOMY, "regula-data")
    if os.path.isdir(regula_src) and not os.path.isdir(regula_dst):
        shutil.copytree(regula_src, regula_dst)
    # Rewrite operational workspace/project paths to the copy.
    # Receipt payloads do not hash these fields; verification
    # below proves the copied chain still verifies.
    db = sqlite3.connect(os.path.join(AUTONOMY, "jobs.db"))
    try:
        for col in ("workspace", "project_path"):
            db.execute(
                "UPDATE jobs SET %s = REPLACE(%s, ?, ?) "
                "WHERE %s LIKE ?" % (col, col, col),
                (src, AUTONOMY, src + "%"))
        db.commit()
        rows = db.execute(
            "SELECT id, status FROM jobs ORDER BY created_at").fetchall()
    finally:
        db.close()
    log("copied store jobs:", rows)
    orig = [r for r in rows if r[1] == "verified_complete"]
    check("original headline job verified_complete in copy",
          bool(orig), rows)
    return orig[-1][0] if orig else rows[-1][0]


# ---------------------------------------------------------------- servers

def start_llama():
    log_path = os.path.join(DATA, "llama-server.log")
    fh = open(log_path, "wb")
    cmd = [LLAMA, "-m", MODEL_GGUF, "--lora", LORA_GGUF,
           "-c", "8192", "--host", "127.0.0.1", "--port",
           str(SERVER_PORT), "--jinja", "-np", "1",
           "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
           "-t", "2", "-tb", "2", "-b", "1024", "-ub", "512",
           "--load-mode", "none"]
    proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                            start_new_session=True)
    deadline = time.time() + 600
    while time.time() < deadline:
        if http_ok("http://127.0.0.1:%d/health" % SERVER_PORT):
            break
        if proc.poll() is not None:
            raise SystemExit("llama server exited %s; log tail: %s"
                             % (proc.returncode, tail(log_path, 20)))
        time.sleep(3)
    else:
        raise SystemExit("llama server /health never 200")
    models = http_json("http://127.0.0.1:%d/v1/models" % SERVER_PORT)
    model_id = ((models.get("data") or [{}])[0].get("id") or "local")
    log("llama up, model_id:", model_id)
    check("llama /health 200", True, model_id)
    return proc, model_id


def stop_proc(proc, name):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=20)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
    log(name, "stopped")


def start_hub(model_id, qemu=False, dead_local_base=False):
    env = dict(os.environ)
    env["HUB_DATA_DIR"] = DATA
    env["HUB_CHAT_PORT"] = str(SERVER_PORT)
    env["CETI_LOCAL_MODEL"] = model_id
    env["CETI_LOCAL_CONTEXT"] = "8192"
    env["CETI_LOCAL_ROLE"] = "any"
    if dead_local_base:
        # UI-batch discipline: bridge-launched workers must
        # never call the live measurement server on :11480.
        # The env-default local profile points at a dead port;
        # the provider-manager record (saved via UI) still
        # probes :11480 for shot 29, then gets disabled.
        env["CETI_LOCAL_BASE"] = "http://127.0.0.1:9/v1"
    if qemu:
        env["CETI_SANDBOX"] = "qemu"
    else:
        env.pop("CETI_SANDBOX", None)
    # A stale Hub from a killed run once held the port and
    # answered health checks against a deleted store while
    # the new Hub died on bind. Free the port first and
    # verify the listener is our process.
    subprocess.run(["fuser", "-k", "%d/tcp" % HUB_PORT],
                   capture_output=True)
    for _ in range(30):
        if not http_ok("http://127.0.0.1:%d/" % HUB_PORT, timeout=2):
            break
        time.sleep(1)
    log_path = os.path.join(DATA, "hub-qemu.log" if qemu else "hub.log")
    fh = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "hub", "web", "--port", str(HUB_PORT)],
        cwd=REPO, env=env, stdout=fh, stderr=subprocess.STDOUT,
        start_new_session=True)
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("hub exited %s; log tail: %s"
                             % (proc.returncode, tail(log_path, 20)))
        if http_ok("http://127.0.0.1:%d/" % HUB_PORT):
            out = subprocess.run(
                ["fuser", "%d/tcp" % HUB_PORT],
                capture_output=True, text=True).stdout
            if str(proc.pid) in out.split():
                log("hub up pid", proc.pid, "qemu=", qemu)
                return proc
            log("port held by another pid (%s); waiting" % out.strip())
        time.sleep(2)
    raise SystemExit("hub never came up")


# ------------------------------------------------- measurement timing

SYS_LOG = os.path.join(RESULTS, "lora-patched.log")


def sys_current_task():
    """(condition, task_id) of the running sys_measure task."""
    cur = (None, None)
    for line in tail(SYS_LOG, 60).splitlines():
        line = line.strip()
        if line.startswith("== "):
            parts = line.split()
            if len(parts) >= 3:
                cur = (parts[1], parts[2])
    return cur


def wait_task_boundary(timeout_s=2700, poll_s=20):
    """Wait until sys_measure moves to a new task (or ends).

    Returns (prev_task, next_task). Used to time the provider
    test and the QEMU compile so they land in the gap after
    the current task finishes instead of starving it.
    """
    prev = sys_current_task()
    log("waiting for sys_measure task boundary after", prev)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if not proc_running("[s]ys_measure.py.*lora-patched"):
            log("sys_measure ended; boundary is now")
            return prev, sys_current_task()
        cur = sys_current_task()
        if cur != prev:
            log("task boundary:", prev, "->", cur)
            return prev, cur
        time.sleep(poll_s)
    log("task boundary wait timed out; proceeding anyway")
    return prev, sys_current_task()


def slot_idle():
    try:
        slots = http_json("http://127.0.0.1:%d/slots" % SERVER_PORT,
                          timeout=10)
        if isinstance(slots, list) and slots:
            return all(not s.get("is_processing") for s in slots)
    except Exception:
        pass
    return False


def wait_slot_idle(timeout_s=7200, poll_s=3):
    """Wait until the measurement server's slot is idle.

    The probe must own the single slot from the start: queued
    behind a multi-minute measurement call it times out. At an
    idle moment the probe enqueues first and completes.
    """
    log("waiting for measurement server slot idle")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if slot_idle():
            log("slot idle")
            return True
        time.sleep(poll_s)
    log("slot-idle wait timed out")
    return False


SHIM_PORT = 11481
SHIM_MODEL = "scripted-shim"


def start_shim():
    """Deterministic OpenAI-compatible provider shim.

    UI-batch discipline (parent, 2026-12-16): shots that
    would contend with the measurement server on :11480 run
    against this scripted shim instead, labelled honestly in
    RELEASE-SHOTS.md. The shim answers the real capability
    probe (models/props/tool-call chat) deterministically.
    """
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def _json(self, obj, status=200):
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/v1/models"):
                self._json({"object": "list", "data": [
                    {"id": SHIM_MODEL, "object": "model"}]})
            elif self.path.startswith("/props"):
                self._json({"model_path": SHIM_MODEL,
                            "n_ctx": 8192})
            elif self.path.startswith("/health"):
                self._json({"status": "ok"})
            else:
                self._json({"error": "not found"}, status=404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            if self.path.startswith("/v1/chat/completions"):
                try:
                    with open("/tmp/release-shim-delay") as fh:
                        delay = min(float(fh.read().strip() or 0),
                                    150.0)
                except Exception:
                    delay = 0.0
                if delay > 0:
                    time.sleep(delay)
            try:
                body = json.loads(raw.decode() or "{}")
            except Exception:
                body = {}
            if not self.path.startswith("/v1/chat/completions"):
                self._json({"error": "not found"}, status=404)
                return
            tools = body.get("tools") or []
            if tools:
                name = ((tools[0].get("function") or {})
                        .get("name") or "ceti_ping")
                msg = {"role": "assistant", "content": None,
                       "tool_calls": [{
                           "id": "call_shim_1", "type": "function",
                           "function": {
                               "name": name,
                               "arguments": json.dumps(
                                   {"value": "ok"})}}]}
            else:
                msg = {"role": "assistant",
                       "content": "Scripted shim reply."}
            self._json({
                "id": "chatcmpl-shim", "object": "chat.completion",
                "model": SHIM_MODEL,
                "choices": [{"index": 0, "message": msg,
                             "finish_reason": "tool_calls"
                             if tools else "stop"}],
                "usage": {"prompt_tokens": 42,
                          "completion_tokens": 12,
                          "total_tokens": 54}})

        def log_message(self, *_args):
            pass

    with open("/tmp/release-shim-delay", "w") as fh:
        fh.write("0")
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", SHIM_PORT), Handler)
    threading.Thread(target=server.serve_forever,
                     daemon=True).start()
    log("scripted provider shim up on :%d" % SHIM_PORT)
    return server


def live_model_id():
    models = http_json("http://127.0.0.1:%d/v1/models" % SERVER_PORT,
                       timeout=30)
    return ((models.get("data") or [{}])[0].get("id") or "local")


# ---------------------------------------------------------------- runtime helpers

def make_runtime(store, provider):
    from hub.engineering import policy as _policy
    from hub.engineering import runtime as _runtime
    cap = _policy.CapabilityProfile(allow_escalation=False)
    rt = _runtime.Runtime(
        store, data_dir=os.path.join(AUTONOMY, "regula-data"),
        provider=provider, profile=cap)
    return rt, cap


def real_router(store, model_id):
    from hub.engineering import router as _router
    profiles = [_router.ProviderProfile(
        "assisted-local", "http://127.0.0.1:%d/v1" % SERVER_PORT,
        model_id, kind="local_llama", external=False,
        allow_private_data=True, priority=0,
        context_limit=8192, role="worker")]
    return _router.Router(profiles=profiles, store=store)


def _tool_msg(name, args, cid):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def _final(text):
    return {"role": "assistant", "content": text}


def scripted_provider(sequence, label):
    state = {"i": 0}

    def provider(request):
        if "tools" not in request:
            return {"message": {"content": "no plan"},
                    "usage": {"prompt_tokens": 1,
                              "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "scripted", "model": label,
                    "routing_reason": "release-shot scripted"}
        i = state["i"]
        state["i"] += 1
        msg = sequence[min(i, len(sequence) - 1)]
        return {"message": msg,
                "usage": {"prompt_tokens": 100,
                          "completion_tokens": 20,
                          "total_tokens": 120},
                "provider": "scripted", "model": label,
                "routing_reason": "release-shot scripted"}
    return provider


def small_project(name, files):
    proj = os.path.join(DATA, "projects", name, "project")
    os.makedirs(proj, exist_ok=True)
    for rel, text in files.items():
        full = os.path.join(proj, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text)
    return proj


def seed_waiting_job(store):
    """Scripted fetch_url park -> waiting_approval (seeded extra)."""
    import sys_measure as sm
    proj = small_project("waiting", {
        "notes.txt": "Release-shot queue seed workspace.\n"})
    seq = [_tool_msg("fetch_url",
                     {"url": "https://example.com/status"}, "f1"),
           _final("Fetched the status page.")]
    rt, cap = make_runtime(store, scripted_provider(seq, "scripted-fetch"))
    job_id = rt.create_job(
        "Fetch https://example.com/status and report what it says.",
        project_path=proj,
        criteria=[{"type": "file_exists", "path": "notes.txt"}],
        budgets=dict(sm.BUDGETS), disclosure_policy="external_ok",
        profile=cap, plan_with_provider=False, assisted_mode=False)
    job = rt.run_job(job_id)
    ok = check("waiting seed parked at waiting_approval",
               (job or {}).get("status") == "waiting_approval",
               (job or {}).get("status"))
    SUMMARY["seeded"].append({
        "job": job_id, "kind": "waiting_approval fetch_url park",
        "parked": ok})
    return job_id


# ---------------------------------------------------------------- UI helpers

def png_dims(path):
    with open(path, "rb") as fh:
        head = fh.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    w, h = struct.unpack(">II", head[16:24])
    return w, h


def shot(page, name, note):
    path = os.path.join(OUT, name + ".png")
    page.screenshot(path=path)
    dims = png_dims(path)
    size = os.path.getsize(path)
    ok = check("shot %s 1440x900" % name,
               dims == (1440, 900) and size > 20000,
               "dims=%s bytes=%d" % (dims, size))
    SUMMARY["shots"][name] = {"file": "docs/engineering/screenshots/"
                              + name + ".png", "bytes": size,
                              "dims": dims, "shows": note, "ok": ok}
    log("captured", path, size)
    return path


def el_text(page, selector):
    try:
        return page.evaluate(
            "() => { const e = document.querySelector(%s);"
            " return e ? e.textContent : ''; }" % json.dumps(selector))
    except Exception:
        return ""


def wait_js(page, js, timeout_s=60, poll_ms=500):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if page.evaluate(js):
                return True
        except Exception:
            pass
        page.wait_for_timeout(poll_ms)
    return False


def scroll_to(page, selector):
    page.evaluate(
        "() => { const e = document.querySelector(%s);"
        " if (e) e.scrollIntoView({block:'start'}); }"
        % json.dumps(selector))
    page.wait_for_timeout(700)


def open_console(page):
    # The Hub UI polls continuously, so networkidle may never
    # fire (observed under measurement contention); navigate
    # on domcontentloaded and wait for the tab explicitly.
    for _attempt in (1, 2):
        try:
            page.goto("http://127.0.0.1:%d/" % HUB_PORT,
                      wait_until="domcontentloaded", timeout=120000)
            break
        except Exception as e:
            log("goto retry after:", str(e)[:160])
            page.wait_for_timeout(5000)
    page.wait_for_selector('.view-tabs [data-tab="console"]',
                           timeout=120000)
    page.wait_for_timeout(2500)
    tab = page.locator('.view-tabs [data-tab="console"]').first
    if tab.count():
        try:
            tab.scroll_into_view_if_needed(timeout=60000)
            tab.click(timeout=120000)
        except Exception as e:
            log("tab click fallback:", str(e)[:140])
            page.evaluate("() => showTab('console')")
    page.wait_for_timeout(2000)
    return wait_js(
        page, "() => !document.getElementById('view-console').hidden",
        timeout_s=30)


def click_resilient(page, selector, js_fallback=None):
    """Click with a long timeout; fall back to the element's
    own handler via JS when CPU starvation blocks actionability
    (observed: click timeouts mid-action under measurement
    contention). The fallback invokes the same UI handler."""
    try:
        loc = page.locator(selector).first
        loc.scroll_into_view_if_needed(timeout=60000)
        loc.click(timeout=120000)
        return
    except Exception as e:
        log("click fallback for %s: %s" % (selector, str(e)[:140]))
    if js_fallback:
        page.evaluate(js_fallback)
    else:
        page.evaluate(
            "() => { const e = document.querySelector(%s);"
            " if (e) e.click(); }" % json.dumps(selector))


def load_job_ui(page, job_id, timeout_s=60):
    page.fill("#engJobId", job_id)
    click_resilient(page, "#engLoad",
                    "() => engLoadJob()")
    return wait_js(
        page,
        "() => document.getElementById('engJobId').value === %s"
        " && document.getElementById('engState').textContent"
        " !== 'Idle'" % json.dumps(job_id),
        timeout_s=timeout_s)


# ---------------------------------------------------------------- shots 28/29

def capture_28(page, note=None):
    ok = open_console(page)
    check("28 console visible after code tab", ok)
    wait_js(page,
            "() => document.getElementById('engJobs')"
            ".textContent.length > 20", timeout_s=30)
    page.wait_for_timeout(1500)
    shot(page, "28-release-code-tab",
         note or "Code tab default view: console panels, jobs "
         "queue populated, telemetry strip live.")


def capture_29(page, model_id, live_server=False, base=None):
    page.fill("#engProvName", "local")
    page.select_option("#engProvKind", "local_llama")
    page.select_option("#engProvRole", "any")
    page.fill("#engProvBase",
              base or "http://127.0.0.1:%d/v1" % SERVER_PORT)
    page.fill("#engProvModel", model_id)
    page.fill("#engProvKeyEnv", "")
    click_resilient(page, "#engProvSave", "() => engSaveProvider()")
    ok = wait_js(
        page,
        "() => document.getElementById('engProviders')"
        ".textContent.includes('local_llama')", timeout_s=30)
    check("29 provider saved via UI", ok,
          el_text(page, "#engProviders")[:200])
    verified = False
    probe_path = "ui-test-button"
    for attempt in (1, 2):
        if live_server:
            # Own the single slot from the start: queued
            # behind a multi-minute measurement call, the
            # probe's client timeout expires.
            wait_slot_idle()
        try:
            btn = page.locator("#engProviders button",
                               has_text="Test").first
            btn.scroll_into_view_if_needed(timeout=60000)
            btn.click(timeout=120000)
        except Exception as e:
            log("test click fallback to UI handler:", str(e)[:160])
            page.evaluate("() => engTestProvider('local')")
        verified = wait_js(
            page,
            "() => document.getElementById('engProviders')"
            ".textContent.includes('tools: verified')",
            timeout_s=240)
        log("provider test attempt", attempt, "verified:", verified,
            "state:", el_text(page, "#engState")[:160])
        if verified:
            break
        page.wait_for_timeout(3000)
    if not verified and live_server:
        # Same probe code path (ProviderStore.test ->
        # model_capabilities) with a client timeout that can
        # queue behind measurement calls; the persisted
        # capabilities are what the UI badge renders.
        from hub.engineering.providers import ProviderStore
        wait_slot_idle()
        result = ProviderStore(
            os.path.join(AUTONOMY, "providers.json")).test(
                "local", timeout=900.0)
        log("provider store.test fallback result:", result)
        probe_path = "store.test(timeout=900)"
        page.evaluate("() => engLoadProviders()")
        verified = wait_js(
            page,
            "() => document.getElementById('engProviders')"
            ".textContent.includes('tools: verified')",
            timeout_s=60)
    SUMMARY["provider_probe_path"] = probe_path
    check("29 provider test tools: verified", verified,
          el_text(page, "#engState")[:200])
    caps = {}
    try:
        with open(os.path.join(AUTONOMY, "providers.json"),
                  encoding="utf-8") as fh:
            recs = json.load(fh).get("providers") or []
        for rec in recs:
            if rec.get("name") == "local":
                caps = rec.get("capabilities") or {}
    except Exception as e:
        log("providers.json read failed:", e)
    check("29 structured_output verified (persisted probe)",
          caps.get("structured_output") == "verified", caps)
    SUMMARY["provider_test"] = caps
    scroll_to(page, "#engProviders")
    page.wait_for_timeout(800)
    shot(page, "29-release-provider-manager",
         "Provider manager: local provider at %s with "
         "tools: verified badge after the connection test; "
         "persisted probe has structured_output verified and "
         "real latency.%s"
         % (base or "http://127.0.0.1:%d/v1" % SERVER_PORT,
            " Scripted provider shim (measurement server on "
            ":11480 left untouched; see RELEASE-SHOTS.md)."
            if not live_server else ""))


# ---------------------------------------------------------------- rerun 30/32/31

TERMINAL = ("verified_complete", "reported", "failed",
            "budget_exhausted", "cancelled", "paused")


def assisted_event_count(store, job_id):
    kinds = ("assisted_grammar", "assisted_repair",
             "assisted_early_exit", "assisted_progress_guard",
             "assisted_deterministic_step", "assisted_recovery",
             "assisted_claim_check")
    return sum(1 for e in store.list_events(job_id, limit=4000)
               if e.get("kind") in kinds)


def approve_pending(job_id):
    """Operator-approve pending approvals, then resume via API."""
    try:
        out = http_json(
            "http://127.0.0.1:%d/api/engineering/approvals?job=%s"
            % (HUB_PORT, job_id))
        for ap in out.get("approvals") or []:
            if ap.get("status") == "pending":
                http_json(
                    "http://127.0.0.1:%d/api/engineering/approvals"
                    "/%s/decision" % (HUB_PORT, ap["id"]),
                    {"decision": "approve",
                     "note": "release-shot operator approval"})
                log("approved", ap["id"])
        http_json("http://127.0.0.1:%d/api/engineering/jobs/%s/resume"
                  % (HUB_PORT, job_id), {})
    except Exception as e:
        log("approve_pending failed:", e)


def capture_30(page, store, job_id):
    ok = load_job_ui(page, job_id)
    check("30 job loaded in UI", ok)
    ok = wait_js(
        page,
        "() => { const t = document.getElementById('engTools');"
        " return t && !t.textContent.includes('No tool calls yet')"
        " && t.textContent.includes('assisted_'); }",
        timeout_s=120)
    check("30 tool events + assisted telemetry in frame", ok,
          el_text(page, "#engTools")[:300])
    scroll_to(page, "#engTools")
    shot(page, "30-release-assisted-midrun",
         "Assisted rerun mid-run: tool calls/results streaming "
         "with assisted_* mechanism events, live telemetry "
         "(tokens, decode speed) in the right panel.")


def capture_32(page, store, rt, cap):
    import sys_measure as sm
    for n in (1, 2, 3):
        proj = small_project("extra%d" % n, {
            "notes.txt": "Seed workspace %d for the release "
                         "jobs-queue shot.\n" % n,
            "data.csv": "name,value\nalpha,1\nbeta,2\n"})
        jid = rt.create_job(
            "Write a README.md describing the files in this "
            "workspace (seed %d), then verify it exists." % n,
            project_path=proj,
            criteria=[{"type": "file_exists", "path": "README.md"}],
            budgets=dict(sm.BUDGETS),
            disclosure_policy="local_only", profile=cap,
            plan_with_provider=False, assisted_mode=True)
        SUMMARY["seeded"].append({
            "job": jid, "kind": "queue extra %d" % n})
        log("queue extra", n, jid)
        if n == 2:
            break
    groups_ok = False
    for _ in range(6):
        click_resilient(page, "#engRefreshJobs", "() => engRefreshJobs()")
        page.wait_for_timeout(2000)
        text = el_text(page, "#engJobs")
        groups_ok = all(g in text for g in
                        ("Running", "Waiting on you", "Queued",
                         "Completed"))
        log("queue groups:", groups_ok, text[:240].replace("\n", " "))
        if groups_ok:
            break
        page.wait_for_timeout(3000)
    if not groups_ok:
        proj = small_project("extra3", {"notes.txt": "seed 3\n"})
        jid = rt.create_job(
            "Write a README.md describing this workspace (seed 3), "
            "then verify it exists.", project_path=proj,
            criteria=[{"type": "file_exists", "path": "README.md"}],
            budgets=dict(sm.BUDGETS),
            disclosure_policy="local_only", profile=cap,
            plan_with_provider=False, assisted_mode=True)
        SUMMARY["seeded"].append({"job": jid, "kind": "queue extra 3"})
        click_resilient(page, "#engRefreshJobs", "() => engRefreshJobs()")
        page.wait_for_timeout(2500)
        text = el_text(page, "#engJobs")
        groups_ok = all(g in text for g in
                        ("Running", "Waiting on you", "Queued",
                         "Completed"))
    check("32 queue shows Running/Waiting/Queued/Completed",
          groups_ok, el_text(page, "#engJobs")[:300])
    scroll_to(page, "#engJobs")
    shot(page, "32-release-jobs-queue",
         "Jobs queue: Running (assisted rerun + seeded extra), "
         "Waiting on you (seeded fetch park), Queued with FIFO "
         "position (seeded extra), Completed (copied headline "
         "job). Seeded extras are real jobs, labelled in the "
         "capture summary.")


def rerun_headline(page, store, task, model_id):
    import sys_measure as sm
    import run_tool_usage as suite
    suite._raise_transport_timeouts()
    rt, cap = make_runtime(store, real_router(store, model_id))
    criteria, _notes = sm.criteria_for(task)
    for attempt in (1, 2, 3):
        root = os.path.join(DATA, "projects",
                            "rerun%d" % attempt)
        project = os.path.join(root, "project")
        os.makedirs(project, exist_ok=True)
        goal, http, _sn = sm.setup_project(task, project)
        job_id = rt.create_job(
            goal, project_path=project, criteria=criteria,
            budgets=dict(sm.BUDGETS),
            disclosure_policy="local_only", profile=cap,
            plan_with_provider=False, assisted_mode=True)
        log("rerun attempt", attempt, "job", job_id)
        outcome = {}

        def run():
            try:
                outcome["job"] = rt.run_job(job_id)
            except Exception as e:  # noqa: BLE001
                outcome["error"] = "%s: %s" % (type(e).__name__, e)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # Mid-run window: >=3 finished tool calls + assisted
        # events, job still running.
        midrun = False
        deadline = time.time() + 3600
        while time.time() < deadline:
            journal = store.journal_list(job_id)
            finished = [r for r in journal
                        if r.get("status") == "finished"]
            job = store.get_job(job_id) or {}
            status = job.get("status")
            acount = assisted_event_count(store, job_id)
            log("rerun poll: finished=%d assisted=%d status=%s"
                % (len(finished), acount, status))
            if len(finished) >= 3 and acount >= 1 \
                    and status == "running":
                midrun = True
                break
            if status == "waiting_approval":
                approve_pending(job_id)
            if status in TERMINAL:
                break
            time.sleep(10)
        check("rerun attempt %d mid-run window" % attempt, midrun,
              (store.get_job(job_id) or {}).get("status"))
        if midrun:
            capture_30(page, store, job_id)
            capture_32(page, store, rt, cap)
        # Wait for terminal state (bridge worker may own the
        # lease; store status is the truth either way).
        deadline = time.time() + 6600
        while time.time() < deadline:
            job = store.get_job(job_id) or {}
            status = job.get("status")
            if status == "waiting_approval":
                approve_pending(job_id)
            if status in TERMINAL:
                break
            time.sleep(15)
        thread.join(timeout=30)
        job = store.get_job(job_id) or {}
        journal = store.journal_list(job_id)
        SUMMARY["attempts"].append({
            "attempt": attempt, "job": job_id,
            "status": job.get("status"),
            "tool_sequence": [r.get("tool") for r in journal],
            "assisted_events": assisted_event_count(store, job_id),
            "error": outcome.get("error")})
        log("rerun attempt", attempt, "final:", job.get("status"))
        if http:
            http.stop()
        if job.get("status") == "verified_complete":
            return job_id, rt, cap
        log("rerun attempt did not verify; retrying")
    raise SystemExit("headline rerun never verified_complete "
                     "in 3 attempts")


def capture_31(page, store, job_id):
    ok = load_job_ui(page, job_id)
    check("31 job loaded", ok)
    click_resilient(page, "#engVerify", "() => engVerify()")
    ok = wait_js(
        page,
        "() => document.getElementById('engRegula')"
        ".textContent.includes('VERIFIED')", timeout_s=120)
    check("31 REGULA receipts VERIFIED", ok,
          el_text(page, "#engRegula")[:300])
    state = el_text(page, "#engState")
    check("31 state verified_complete",
          "verified_complete" in state, state)
    tasks = el_text(page, "#engTasks")
    prog = el_text(page, "#engTaskProgress")
    check("31 tasks complete", "done" in prog, prog + " | " + tasks[:200])
    scroll_to(page, "#engTasks")
    scroll_to(page, "#engRegula")
    page.wait_for_timeout(600)
    shot(page, "31-release-verified-complete",
         "Verified completion: verified_complete state, task "
         "graph complete, REGULA_CORE panel VERIFIED with job "
         "receipts ok against the regula ledger.")


# ---------------------------------------------------------------- 33 chat

def capture_33(page, store, job_id):
    # Operator budget headroom for model answers (counters
    # never reset; limits only grow).
    try:
        http_json(
            "http://127.0.0.1:%d/api/engineering/jobs/%s"
            "/authorize-more" % (HUB_PORT, job_id),
            {"extra": {"max_calls": 12, "max_input_tokens": 150000,
                       "max_output_tokens": 24000,
                       "max_seconds": 5400,
                       "max_tool_executions": 40}}, timeout=30)
        log("authorize-more applied for chat headroom")
    except Exception as e:
        log("authorize-more failed (continuing):", e)
    questions = [
        "What failed?",
        "Why this approach?",
        "What is left to do?",
        "Which verification checks passed? Cite the evidence "
        "for each claim.",
        "Summarize the tool calls that ran, citing the "
        "evidence for each one.",
    ]
    chosen = None
    for q in questions:
        try:
            out = http_json(
                "http://127.0.0.1:%d/api/engineering/jobs/%s/chat"
                % (HUB_PORT, job_id), {"message": q}, timeout=900)
        except Exception as e:
            log("chat call failed:", q, e)
            continue
        cites = out.get("citations") or []
        log("chat:", q, "-> citations:", len(cites),
            "fallback:", out.get("fallback"),
            "answer:", (out.get("answer") or "")[:160])
        SUMMARY.setdefault("chat_attempts", []).append({
            "question": q, "citations": len(cites),
            "fallback": out.get("fallback"),
            "provider": out.get("provider"),
            "model": out.get("model")})
        if cites:
            chosen = q
            break
    check("33 chat answer carries citations", chosen is not None,
          chosen)
    ok = load_job_ui(page, job_id)
    check("33 job loaded", ok)
    ok = wait_js(
        page,
        "() => document.querySelectorAll('#engChat .eng-cite')"
        ".length >= 1", timeout_s=60)
    check("33 citation chips visible", ok,
          el_text(page, "#engChat")[:300])
    scroll_to(page, "#engChat")
    page.evaluate(
        "() => { const c = document.getElementById('engChat');"
        " if (c) c.scrollTop = c.scrollHeight; }")
    page.wait_for_timeout(700)
    shot(page, "33-release-job-chat",
         "Job chat on the verified rerun job: grounded answer "
         "with citation chips resolving to recorded evidence "
         "(question: %s)." % chosen)


# ---------------------------------------------------------------- 34 files

def capture_34(page, store, job_id, task):
    job = store.get_job(job_id) or {}
    workspace = job.get("workspace") or ""
    mds = []
    for base, _dirs, files in os.walk(workspace):
        for f in files:
            if f.lower().endswith(".md"):
                mds.append(os.path.relpath(
                    os.path.join(base, f), workspace))
    mds.sort(key=lambda p: (0 if p == "README.md" else
                            1 if p.endswith("report.md") else 2, p))
    seeded = False
    if not mds:
        with open(os.path.join(workspace, "README.md"), "w",
                  encoding="utf-8") as fh:
            fh.write(
                "# %s — verified workspace\n\n"
                "This workspace is the verified result of the "
                "assisted-mode rerun of test20 task **%s** "
                "(patched base + tool-calling LoRA, assist ON).\n\n"
                "## What is here\n\n"
                "- The files the mission produced or fixed, "
                "verified against the task's acceptance "
                "criteria.\n"
                "- REGULA receipts for every tool call, "
                "verifiable from the console's REGULA_CORE "
                "panel.\n\n"
                "## Verification\n\n"
                "The job ended `verified_complete`: criteria "
                "were checked independently of the model's "
                "report.\n" % (task["id"], task["id"]))
        mds = ["README.md"]
        seeded = True
        SUMMARY["seeded"].append({
            "job": job_id, "kind": "README.md added to rerun "
            "workspace for the file-browser shot"})
    target = mds[0]
    log("34 markdown target:", target, "seeded:", seeded)
    ok = load_job_ui(page, job_id)
    check("34 job loaded", ok)
    ok = wait_js(
        page,
        "() => document.querySelectorAll('#engFbList .eng-fb-row')"
        ".length >= 1", timeout_s=60)
    check("34 file list populated", ok,
          el_text(page, "#engFbList")[:200])
    parts = target.split("/")
    for depth, part in enumerate(parts):
        last = depth == len(parts) - 1
        label = part if last else part + "/"
        clicked = page.evaluate(
            "() => { const rows = document.querySelectorAll("
            "'#engFbList .eng-fb-row');"
            " for (const r of rows) {"
            "   if (r.textContent.includes(%s)) { r.click();"
            "     return true; } } return false; }"
            % json.dumps(label))
        check("34 select %s" % label, clicked)
        page.wait_for_timeout(600)
        click_resilient(page, "#engFbOpen", "() => engFbOpenSel()")
        page.wait_for_timeout(1500)
    ok = wait_js(
        page,
        "() => { const m = document.getElementById('engMdView');"
        " return m && !m.hidden && m.textContent.trim().length > 40; }",
        timeout_s=60)
    md_html = page.evaluate(
        "() => document.getElementById('engMdView').innerHTML")
    check("34 markdown rendered", ok and ("<h" in md_html
          or "<p" in md_html), md_html[:200])
    scroll_to(page, "#engMdView")
    shot(page, "34-release-file-browser",
         "File browser on the rerun job workspace: %s opened "
         "and rendered GitHub-style in the File pane%s."
         % (target, " (README seeded: the task workspace had "
            "no markdown file)" if seeded else ""))
    SUMMARY["shots"]["34-release-file-browser"]["seeded_readme"] = seeded


# ---------------------------------------------------------------- 35 QEMU

HELLO_C = (
    "#include <stdio.h>\n\n"
    "int main(void) {\n"
    "    printf(\"Hello from CETI guest\\n\");\n"
    "    return 0;\n"
    "}\n")


def capture_35(page, store, model_id, hub_proc,
               dead_local_base=False):
    stop_proc(hub_proc, "hub (pre-qemu restart)")
    os.environ["CETI_SANDBOX"] = "qemu"
    # 2 GB guest (the sandbox default): the 509 MB
    # uncompressed initramfs fails to unpack into a 1 GB
    # guest's rootfs ("Initramfs unpacking failed: write
    # error", observed 2026-12-17).
    os.environ["CETI_QEMU_MEM_MB"] = "2048"
    try:
        proj = small_project("qemu", {
            "README.txt": "QEMU guest compile mission workspace.\n"})
        seq = [
            _tool_msg("write_file",
                      {"path": "hello.c", "content": HELLO_C}, "w1"),
            _tool_msg("run_console", {
                "command": "gcc -O2 -Wall -o hello hello.c "
                           "&& ./hello "
                           "&& echo \"guest interfaces: "
                           "$(ls /sys/class/net)\"",
                "timeout": 600}, "c1"),
            _final("Wrote hello.c, compiled it with gcc in the "
                   "QEMU guest and ran it: Hello from CETI "
                   "guest (exit 0). The guest has loopback "
                   "only (network: none)."),
        ]
        rt, cap = make_runtime(
            store, scripted_provider(seq, "scripted-qemu"))
        criteria = [
            {"type": "file_exists", "path": "hello.c"},
            {"type": "file_contains", "path": "hello.c",
             "text": "Hello from CETI guest"},
            {"type": "file_exists", "path": "hello"},
            {"type": "command_exit_zero", "argv": ["./hello"],
             "timeout": 300},
        ]
        budgets = {"max_calls": 12, "max_input_tokens": 150000,
                   "max_output_tokens": 24000, "max_seconds": 1800,
                   "max_tool_executions": 40, "max_retries": 2,
                   "max_concurrent_workers": 1, "max_cost": None}
        job_id = rt.create_job(
            # Goal wording avoids the word QEMU: the planner
            # would infer a qemu_arm capability prerequisite,
            # which the guest rightly lacks. The guest is
            # selected by the sandbox backend, not the goal.
            "Write hello.c that prints a greeting, compile it "
            "with gcc and run it.",
            project_path=proj, criteria=criteria, budgets=budgets,
            disclosure_policy="local_only", profile=cap,
            plan_with_provider=False, assisted_mode=False)
        log("qemu job", job_id)
        # Warm the guest before the job runs: the planner's
        # deterministic ensure_capability probe allows only
        # 20 s, less than a cold TCG guest boot under box
        # contention, so a cold probe reads gcc as missing
        # and the job fails on the host-install gate. Guests
        # persist per workspace in this process.
        from hub.engineering import executor as _executor
        ws = (store.get_job(job_id) or {}).get("workspace") or proj
        warm = _executor.run_argv(["gcc", "--version"], ws,
                                  timeout=900, max_output=4000)
        log("guest warm-up:", warm.get("exit_code"),
            (warm.get("stdout") or "")[:80].replace("\n", " "),
            warm.get("isolation"), warm.get("network"))
        check("35 guest warm-up gcc probe ok",
              warm.get("exit_code") == 0, warm.get("error"))
        outcome = {}

        def run():
            try:
                outcome["job"] = rt.run_job(job_id)
            except Exception as e:  # noqa: BLE001
                outcome["error"] = "%s: %s" % (type(e).__name__, e)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # Let the scripted runtime take the lease before the
        # Hub (qemu env) can dispatch its own worker.
        deadline = time.time() + 120
        while time.time() < deadline:
            lease = None
            try:
                lease = store.get_lease(job_id)
            except Exception:
                pass
            status = (store.get_job(job_id) or {}).get("status")
            if lease or status == "running":
                break
            time.sleep(2)
        hub2 = start_hub(model_id, qemu=True,
                         dead_local_base=dead_local_base)
        try:
            deadline = time.time() + 1500
            while time.time() < deadline:
                status = (store.get_job(job_id) or {}).get("status")
                if status in TERMINAL:
                    break
                time.sleep(10)
            thread.join(timeout=30)
            job = store.get_job(job_id) or {}
            journal = store.journal_list(job_id)
            run_rows = [r for r in journal
                        if r.get("tool") == "run_console"]
            outcome_net = None
            outcome_iso = None
            outcome_out = ""
            outcome_err = ""
            for r in run_rows:
                res = r.get("result") or r.get("result_json") or {}
                if isinstance(res, str):
                    try:
                        res = json.loads(res)
                    except Exception:
                        res = {}
                outcome_net = res.get("network")
                outcome_iso = res.get("isolation")
                outcome_out = res.get("stdout") or ""
                outcome_err = res.get("stderr") or ""
            log("qemu job final:", job.get("status"),
                "network:", outcome_net, "isolation:", outcome_iso,
                "stdout:", outcome_out[:160],
                "stderr:", outcome_err[:300])
            check("35 qemu job verified_complete",
                  job.get("status") == "verified_complete",
                  job.get("status"))
            check("35 guest stdout + network none (journal)",
                  "Hello from CETI guest" in outcome_out
                  and outcome_net == "none"
                  and str(outcome_iso or "").startswith("qemu"),
                  "net=%s iso=%s out=%s"
                  % (outcome_net, outcome_iso, outcome_out[:120]))
            SUMMARY["qemu"] = {
                "job": job_id, "status": job.get("status"),
                "network": outcome_net, "isolation": outcome_iso,
                "stdout": outcome_out[:400],
                "error": outcome.get("error")}
            ok = open_console(page)
            check("35 console visible (qemu hub)", ok)
            ok = load_job_ui(page, job_id)
            check("35 job loaded", ok)
            ok = wait_js(
                page,
                "() => document.getElementById('engTools')"
                ".textContent.includes('Hello from CETI guest')"
                " || document.getElementById('engTerm')"
                ".textContent.includes('Hello from CETI guest')",
                timeout_s=90)
            check("35 guest stdout in frame", ok,
                  el_text(page, "#engTerm")[-300:])
            ok = wait_js(
                page,
                "() => document.getElementById('engIsolation')"
                ".textContent.includes('qemu')", timeout_s=60)
            check("35 isolation qemu label in frame", ok,
                  el_text(page, "#engIsolation"))
            scroll_to(page, "#engTools")
            page.evaluate(
                "() => { const t = document.getElementById"
                "('engTerm'); if (t) t.scrollTop = t.scrollHeight; }")
            page.wait_for_timeout(800)
            shot(page, "35-release-qemu-compile",
                 "QEMU guest compile: run_console gcc build + "
                 "run in the toolchain guest, guest stdout "
                 "'Hello from CETI guest' with loopback-only "
                 "interfaces, ISOLATION qemu+tcg, job "
                 "verified_complete (journal outcome network: "
                 "none). Hub restarted with CETI_SANDBOX=qemu "
                 "for this frame so the isolation telemetry "
                 "matches the backend the job ran under; same "
                 "store and browser session.")
        finally:
            stop_proc(hub2, "hub (qemu)")
            try:
                from hub.engineering import executor as _exec
                _exec.stop_qemu_guests()
            except Exception:
                pass
    finally:
        os.environ.pop("CETI_SANDBOX", None)


# ---------------------------------------------------------------- UI batch

CALC_README = """# calc workspace

Small arithmetic helpers used by the CETI code console
release screenshots.

## Layout

- `calc.py` — the `add` helper under repair.
- `notes.txt` — operator notes for the mission.
- `data.csv` — sample measurements the mission can read.

## Verification

The mission that produced this workspace ended
`verified_complete`: the fix was checked independently
against the acceptance criteria, and every tool call
carries a REGULA receipt.

```python
from calc import add

assert add(2, 3) == 5
```
"""


def seed_completed_job(store):
    """Scripted-provider assisted job -> verified_complete.

    Deterministic UI-batch seed: real runtime, real receipts,
    scripted model turns (labelled seeded in the summary).
    """
    import sys_measure as sm
    proj = small_project("calc", {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "README.md": CALC_README,
        "notes.txt": "add() subtracts instead of adding; "
                     "fix calc.py.\n",
        "data.csv": "name,value\nalpha,1\nbeta,2\n"})
    seq = [
        _tool_msg("read_file", {"path": "calc.py"}, "r1"),
        _tool_msg("edit_file",
                  {"path": "calc.py", "old_text": "return a - b",
                   "new_text": "return a + b"}, "e1"),
        _final("Fixed calc.py: add() now returns a + b."),
    ]
    criteria = [{"type": "file_contains", "path": "calc.py",
                 "text": "return a + b"}]
    for assisted in (True, False):
        rt, cap = make_runtime(
            store, scripted_provider(seq, "scripted-calc"))
        job_id = rt.create_job(
            "fix calc.py add function", project_path=proj,
            criteria=criteria, budgets=dict(sm.BUDGETS),
            disclosure_policy="local_only", profile=cap,
            plan_with_provider=False, assisted_mode=assisted)
        job = rt.run_job(job_id)
        status = (job or {}).get("status")
        log("seed completed job assisted=%s -> %s"
            % (assisted, status))
        if status == "verified_complete":
            SUMMARY["seeded"].append({
                "job": job_id, "kind": "completed calc fix "
                "(scripted provider, assisted=%s)" % assisted})
            return job_id
    raise SystemExit("seed completed job never verified")


def slow_provider(sleep_s):
    state = {"i": 0}
    seq = [
        _tool_msg("write_file",
                  {"path": "summary.md",
                   "content": "# Summary\n\nThe workspace holds "
                              "operator notes and sample "
                              "measurements.\n"}, "s1"),
        _final("Wrote summary.md describing the workspace."),
    ]

    def provider(request):
        if "tools" not in request:
            return {"message": {"content": "no plan"},
                    "usage": {"prompt_tokens": 1,
                              "completion_tokens": 1,
                              "total_tokens": 2},
                    "provider": "scripted", "model": "scripted-slow",
                    "routing_reason": "release-shot scripted"}
        if state["i"] == 0:
            time.sleep(sleep_s)
        i = state["i"]
        state["i"] += 1
        return {"message": seq[min(i, len(seq) - 1)],
                "usage": {"prompt_tokens": 100,
                          "completion_tokens": 20,
                          "total_tokens": 120},
                "provider": "scripted", "model": "scripted-slow",
                "routing_reason": "release-shot scripted"}
    return provider


def capture_32_ui(page, store):
    """Jobs queue with all four groups, seeded store state.

    The bridge's single worker slot is occupied by a real
    bridge-dispatched job whose model call sleeps inside the
    scripted shim (120 s), so a second created job stays
    Queued; the waiting seed and the completed seed fill
    Waiting/Completed. (A driver-thread slow job does not
    hold Running: assisted deterministic steps can satisfy
    file_exists criteria before the provider call, and the
    bridge worker drains create-only jobs in seconds.)
    """
    import sys_measure as sm
    rt, cap = make_runtime(store, scripted_provider(
        [_final("seed")], "queue-seed"))
    try:
        http_json(
            "http://127.0.0.1:%d/api/engineering/providers"
            % HUB_PORT,
            {"name": "local", "kind": "local_llama",
             "role_hint": "any",
             "base": "http://127.0.0.1:%d/v1" % SHIM_PORT,
             "model": SHIM_MODEL, "key_env": "",
             "enabled": True}, timeout=30)
        enabled_ok = True
    except Exception as e:
        enabled_ok = False
        log("32 provider enable failed:", e)
    check("32 shim provider enabled for bridge worker", enabled_ok)
    with open("/tmp/release-shim-delay", "w") as fh:
        fh.write("120")
    proj = small_project("bridge-running", {
        "notes.txt": "Summarize this workspace in summary.md.\n"})
    running_id = rt.create_job(
        "Write summary.md summarizing notes.txt, ending with "
        "the line SHIM-DONE.",
        project_path=proj,
        criteria=[{"type": "file_contains", "path": "summary.md",
                   "text": "SHIM-DONE"}],
        budgets=dict(sm.BUDGETS, max_seconds=1200),
        disclosure_policy="local_only", profile=cap,
        plan_with_provider=False, assisted_mode=True)
    SUMMARY["seeded"].append({
        "job": running_id,
        "kind": "bridge running job (shim-delayed model call)"})
    log("32 bridge running candidate", running_id)
    deadline = time.time() + 300
    dispatched = False
    while time.time() < deadline:
        click_resilient(page, "#engRefreshJobs",
                        "() => engRefreshJobs()")
        page.wait_for_timeout(2000)
        if "Running" in el_text(page, "#engJobs"):
            dispatched = True
            break
        time.sleep(2)
    check("32 bridge worker dispatched running job", dispatched,
          (store.get_job(running_id) or {}).get("status"))
    queued_id = rt.create_job(
        "Write a README.md describing the files in this "
        "workspace, then verify it exists.",
        project_path=small_project("queued", {
            "notes.txt": "Seed workspace for the release "
                         "jobs-queue shot.\n"}),
        criteria=[{"type": "file_exists", "path": "README.md"}],
        budgets=dict(sm.BUDGETS), disclosure_policy="local_only",
        profile=cap, plan_with_provider=False, assisted_mode=True)
    SUMMARY["seeded"].append({
        "job": queued_id, "kind": "queued seed"})
    log("32 queued job", queued_id)
    deadline = time.time() + 300
    groups_ok = False
    text = ""
    while time.time() < deadline:
        click_resilient(page, "#engRefreshJobs",
                        "() => engRefreshJobs()")
        page.wait_for_timeout(2000)
        text = el_text(page, "#engJobs")
        groups_ok = all(g in text for g in
                        ("Running", "Waiting on you", "Queued",
                         "Completed"))
        log("queue groups:", groups_ok,
            text[:240].replace("\n", " "))
        if groups_ok:
            break
        time.sleep(2)
    check("32 queue shows Running/Waiting/Queued/Completed",
          groups_ok, text[:300])
    scroll_to(page, "#engJobs")
    page.wait_for_timeout(800)
    shot(page, "32-release-jobs-queue",
         "Jobs queue: Running (bridge-dispatched job whose "
         "model call sleeps in the scripted shim), Waiting "
         "on you (seeded fetch_url approval park), Queued "
         "with FIFO position (seeded create-only job), "
         "Completed (seeded verified calc fix). All jobs "
         "are real runtime jobs in the seeded store; the "
         "live measurement server is untouched.")
    with open("/tmp/release-shim-delay", "w") as fh:
        fh.write("0")
    try:
        http_json(
            "http://127.0.0.1:%d/api/engineering/jobs/%s/cancel"
            % (HUB_PORT, running_id), {}, timeout=30)
    except Exception as e:
        log("32 cancel failed:", e)
    disable_provider()

def disable_provider():
    try:
        http_json("http://127.0.0.1:%d/api/engineering/providers"
                  % HUB_PORT,
                  {"name": "local", "kind": "local_llama",
                   "role_hint": "any",
                   "base": "http://127.0.0.1:%d/v1" % SERVER_PORT,
                   "model": SUMMARY.get("model_id") or "local",
                   "key_env": "", "enabled": False}, timeout=30)
        log("provider record disabled after 29 (bridge workers "
            "stay off the measurement server)")
    except Exception as e:
        log("disable_provider failed:", e)


def ui_main():
    os.environ["HUB_DATA_DIR"] = DATA
    shutil.rmtree(DATA, ignore_errors=True)
    os.makedirs(DATA)
    from hub.web import ensure_identity
    ensure_identity(DATA)
    from hub.engineering import store as _store
    store = _store.Store(AUTONOMY)
    hub_proc = None
    try:
        completed_id = seed_completed_job(store)
        seed_waiting_job(store)
        # Scripted provider shim for shot 29: the measurement
        # server on :11480 is not touched by the UI batch.
        shim = start_shim()
        SUMMARY["shim"] = "http://127.0.0.1:%d/v1" % SHIM_PORT
        try:
            model_id = live_model_id()
        except Exception:
            model_id = SHIM_MODEL
        SUMMARY["model_id"] = model_id
        SUMMARY["completed_seed_job"] = completed_id
        log("measurement model_id (telemetry only):", model_id,
            "sys task:", sys_current_task())
        hub_proc = start_hub(model_id, qemu=False,
                             dead_local_base=True)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=CHROME, args=CHROME_ARGS)
            ctx = browser.new_context(
                viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            errors = []
            page.on("pageerror",
                    lambda e: errors.append(str(e)))

            def fresh_page():
                nonlocal ctx, page
                try:
                    ctx.close()
                except Exception:
                    pass
                ctx = browser.new_context(
                    viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.on("pageerror",
                        lambda e: errors.append(str(e)))
                open_console(page)
                return page

            def step(name, fn):
                try:
                    return fn(page)
                except Exception as e:
                    msg = str(e)
                    if not any(k in msg for k in
                               ("crashed", "closed", "Target",
                                "disconnected", "Timeout")):
                        raise
                    log("step %s hit browser crash (%s); "
                        "rebuilding page and retrying once"
                        % (name, msg[:160]))
                    return fn(fresh_page())

            step("28", lambda p: capture_28(
                p, note="Code tab default view: "
                "console panels visible, jobs queue with "
                "the seeded verified job completed and "
                "the seeded waiting job, telemetry strip "
                "live against the measurement server."))
            step("29", lambda p: capture_29(
                p, SHIM_MODEL, live_server=False,
                base="http://127.0.0.1:%d/v1" % SHIM_PORT))
            disable_provider()
            step("32", lambda p: capture_32_ui(p, store))
            step("34", lambda p: capture_34(
                p, store, completed_id, {"id": "seed-calc"}))
            # 35: proceed in parallel with the measurement
            # (parent all-resources update); record which
            # sys_measure task overlapped the guest compile.
            SUMMARY["qemu_timing"] = {
                "sys_task_at_start": sys_current_task(),
                "started_utc": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.gmtime())}
            try:
                capture_35(page, store, model_id, hub_proc,
                           dead_local_base=True)
            except Exception as e:
                if not any(k in str(e) for k in
                           ("crashed", "closed", "Target",
                            "disconnected", "Timeout")):
                    raise
                log("35 hit browser crash; retrying once")
                capture_35(fresh_page(), store, model_id, None,
                           dead_local_base=True)
            hub_proc = None
            SUMMARY["qemu_timing"]["sys_task_at_end"] = \
                sys_current_task()
            SUMMARY["qemu_timing"]["ended_utc"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.gmtime())
            check("no page errors", not errors, errors[:3])
            browser.close()
    finally:
        stop_proc(hub_proc, "hub")
        try:
            store.close()
        except Exception:
            pass
    failed = [n for n, ok in CHECKS if not ok]
    SUMMARY["checks"] = {"passed": len(CHECKS) - len(failed),
                         "total": len(CHECKS), "failed": failed}
    with open(os.path.join(DATA, "capture-summary-ui.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SUMMARY, fh, indent=2, default=str)
    write_state("UI batch finished. Checks %d/%d passed. "
                "Failed: %s. Summary: %s/capture-summary-ui.json"
                % (len(CHECKS) - len(failed), len(CHECKS),
                   failed, DATA))
    print("checks: %d/%d passed"
          % (len(CHECKS) - len(failed), len(CHECKS)), flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


def ui_resume_main():
    """Resume the UI batch from verified progress (28/29 done).

    Reuses the seeded store in DATA; captures 32/34/35 with a
    fresh page per shot to bound renderer memory.
    """
    os.environ["HUB_DATA_DIR"] = DATA
    for name in ("28-release-code-tab", "29-release-provider-manager"):
        path = os.path.join(OUT, name + ".png")
        ok = os.path.exists(path) and png_dims(path) == (1440, 900)
        check("resume: %s already captured" % name, ok, path)
        SUMMARY["shots"][name] = {
            "file": "docs/engineering/screenshots/%s.png" % name,
            "bytes": os.path.getsize(path) if ok else 0,
            "dims": png_dims(path) if ok else None,
            "shows": "captured in the prior UI run (verified "
                     "1440x900, resumed)", "ok": ok}
    from hub.engineering import store as _store
    store = _store.Store(AUTONOMY)
    completed_id = None
    for job in store.list_jobs(limit=50):
        if job.get("status") == "verified_complete" and \
                "calc.py" in (job.get("goal") or ""):
            completed_id = job["id"]
    check("resume: completed seed job found",
          completed_id is not None, completed_id)
    shim = start_shim()
    SUMMARY["shim"] = "http://127.0.0.1:%d/v1" % SHIM_PORT
    try:
        model_id = live_model_id()
    except Exception:
        model_id = SHIM_MODEL
    SUMMARY["model_id"] = model_id
    hub_proc = None
    try:
        hub_proc = start_hub(model_id, qemu=False,
                             dead_local_base=True)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=CHROME, args=CHROME_ARGS)
            errors = []
            ctx = None
            page = None

            def fresh_page():
                nonlocal ctx, page
                try:
                    if ctx is not None:
                        ctx.close()
                except Exception:
                    pass
                ctx = browser.new_context(
                    viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.on("pageerror",
                        lambda e: errors.append(str(e)))
                open_console(page)
                return page

            def step(name, fn):
                try:
                    return fn(fresh_page())
                except Exception as e:
                    if not any(k in str(e) for k in
                               ("crashed", "closed", "Target",
                                "disconnected", "Timeout")):
                        raise
                    log("step %s hit %s; retrying once"
                        % (name, str(e)[:140]))
                    return fn(fresh_page())

            step("32", lambda p: capture_32_ui(p, store))
            step("34", lambda p: capture_34(
                p, store, completed_id, {"id": "seed-calc"}))
            SUMMARY["qemu_timing"] = {
                "sys_task_at_start": sys_current_task(),
                "started_utc": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.gmtime())}
            try:
                capture_35(fresh_page(), store, model_id, hub_proc,
                           dead_local_base=True)
            except Exception as e:
                if not any(k in str(e) for k in
                           ("crashed", "closed", "Target",
                            "disconnected", "Timeout")):
                    raise
                log("35 hit %s; retrying once" % str(e)[:140])
                capture_35(fresh_page(), store, model_id, None,
                           dead_local_base=True)
            hub_proc = None
            SUMMARY["qemu_timing"]["sys_task_at_end"] = \
                sys_current_task()
            SUMMARY["qemu_timing"]["ended_utc"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.gmtime())
            check("no page errors", not errors, errors[:3])
            browser.close()
    finally:
        stop_proc(hub_proc, "hub")
        try:
            store.close()
        except Exception:
            pass
    failed = [n for n, ok in CHECKS if not ok]
    SUMMARY["checks"] = {"passed": len(CHECKS) - len(failed),
                         "total": len(CHECKS), "failed": failed}
    with open(os.path.join(DATA, "capture-summary-ui.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SUMMARY, fh, indent=2, default=str)
    write_state("UI batch (resumed) finished. Checks %d/%d "
                "passed. Failed: %s. Summary: %s/"
                "capture-summary-ui.json"
                % (len(CHECKS) - len(failed), len(CHECKS),
                   failed, DATA))
    print("checks: %d/%d passed"
          % (len(CHECKS) - len(failed), len(CHECKS)), flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


def ui_35_frame_main():
    """Frame shot 35 from the existing verified QEMU job."""
    os.environ["HUB_DATA_DIR"] = DATA
    os.environ["CETI_SANDBOX"] = "qemu"
    os.environ["CETI_QEMU_MEM_MB"] = "2048"
    from hub.engineering import store as _store
    store = _store.Store(AUTONOMY)
    job_id = None
    outcome = {}
    for job in store.list_jobs(limit=50):
        if job.get("status") != "verified_complete":
            continue
        for r in store.journal_list(job["id"]):
            if r.get("tool") != "run_console":
                continue
            res = r.get("result") or r.get("result_json") or {}
            if isinstance(res, str):
                try:
                    res = json.loads(res)
                except Exception:
                    res = {}
            if res.get("network") == "none" and str(
                    res.get("isolation") or "").startswith("qemu"):
                job_id = job["id"]
                outcome = res
    check("35 existing verified qemu job found",
          job_id is not None, job_id)
    check("35 guest stdout + network none (journal)",
          "Hello from CETI guest" in (outcome.get("stdout") or "")
          and outcome.get("network") == "none",
          "net=%s iso=%s out=%s" % (
              outcome.get("network"), outcome.get("isolation"),
              (outcome.get("stdout") or "")[:120]))
    SUMMARY["qemu"] = {
        "job": job_id, "status": "verified_complete",
        "network": outcome.get("network"),
        "isolation": outcome.get("isolation"),
        "stdout": (outcome.get("stdout") or "")[:400]}
    try:
        model_id = live_model_id()
    except Exception:
        model_id = SHIM_MODEL
    hub_proc = None
    try:
        hub_proc = start_hub(model_id, qemu=True,
                             dead_local_base=True)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=CHROME, args=CHROME_ARGS)
            errors = []
            ctx = None

            def fresh_page():
                nonlocal ctx
                try:
                    if ctx is not None:
                        ctx.close()
                except Exception:
                    pass
                ctx = browser.new_context(
                    viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.on("pageerror",
                        lambda e: errors.append(str(e)))
                open_console(page)
                return page

            def frame(page):
                ok = load_job_ui(page, job_id)
                check("35 job loaded", ok)
                ok = wait_js(
                    page,
                    "() => document.getElementById('engTools')"
                    ".textContent.includes('Hello from CETI guest')"
                    " || document.getElementById('engTerm')"
                    ".textContent.includes('Hello from CETI guest')",
                    timeout_s=90)
                check("35 guest stdout in frame", ok,
                      el_text(page, "#engTerm")[-300:])
                ok = wait_js(
                    page,
                    "() => document.getElementById('engIsolation')"
                    ".textContent.includes('qemu')", timeout_s=60)
                check("35 isolation qemu label in frame", ok,
                      el_text(page, "#engIsolation"))
                scroll_to(page, "#engTools")
                page.evaluate(
                    "() => { const t = document.getElementById"
                    "('engTerm'); if (t) t.scrollTop = "
                    "t.scrollHeight; }")
                page.wait_for_timeout(800)
                shot(page, "35-release-qemu-compile",
                     "QEMU guest compile: run_console gcc build "
                     "+ run in the toolchain guest, guest stdout "
                     "'Hello from CETI guest' with loopback-only "
                     "interfaces, ISOLATION qemu+tcg, job "
                     "verified_complete (journal outcome "
                     "network: none). Hub run with "
                     "CETI_SANDBOX=qemu for this frame so the "
                     "isolation telemetry matches the backend "
                     "the job ran under; same store.")

            try:
                frame(fresh_page())
            except Exception as e:
                if not any(k in str(e) for k in
                           ("crashed", "closed", "Target",
                            "disconnected", "Timeout")):
                    raise
                log("35 frame hit %s; retrying once" % str(e)[:140])
                frame(fresh_page())
            check("no page errors", not errors, errors[:3])
            browser.close()
    finally:
        stop_proc(hub_proc, "hub (qemu)")
        try:
            store.close()
        except Exception:
            pass
        os.environ.pop("CETI_SANDBOX", None)
    failed = [n for n, ok in CHECKS if not ok]
    SUMMARY["checks"] = {"passed": len(CHECKS) - len(failed),
                         "total": len(CHECKS), "failed": failed}
    with open(os.path.join(DATA, "capture-summary-35.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SUMMARY, fh, indent=2, default=str)
    print("checks: %d/%d passed"
          % (len(CHECKS) - len(failed), len(CHECKS)), flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


def ui_35_main():
    """Capture only shot 35 against the existing seeded store."""
    os.environ["HUB_DATA_DIR"] = DATA
    from hub.engineering import store as _store
    store = _store.Store(AUTONOMY)
    shim = start_shim()
    SUMMARY["shim"] = "http://127.0.0.1:%d/v1" % SHIM_PORT
    try:
        model_id = live_model_id()
    except Exception:
        model_id = SHIM_MODEL
    SUMMARY["model_id"] = model_id
    hub_proc = None
    try:
        hub_proc = start_hub(model_id, qemu=False,
                             dead_local_base=True)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=CHROME, args=CHROME_ARGS)
            ctx = browser.new_context(
                viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            errors = []
            page.on("pageerror",
                    lambda e: errors.append(str(e)))
            open_console(page)
            SUMMARY["qemu_timing"] = {
                "sys_task_at_start": sys_current_task(),
                "started_utc": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.gmtime())}
            try:
                capture_35(page, store, model_id, hub_proc,
                           dead_local_base=True)
            except Exception as e:
                if not any(k in str(e) for k in
                           ("crashed", "closed", "Target",
                            "disconnected", "Timeout")):
                    raise
                log("35 hit %s; retrying once" % str(e)[:140])
                ctx.close()
                ctx = browser.new_context(
                    viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.on("pageerror",
                        lambda e: errors.append(str(e)))
                open_console(page)
                capture_35(page, store, model_id, None,
                           dead_local_base=True)
            hub_proc = None
            SUMMARY["qemu_timing"]["sys_task_at_end"] = \
                sys_current_task()
            SUMMARY["qemu_timing"]["ended_utc"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.gmtime())
            check("no page errors", not errors, errors[:3])
            browser.close()
    finally:
        stop_proc(hub_proc, "hub")
        try:
            store.close()
        except Exception:
            pass
    failed = [n for n, ok in CHECKS if not ok]
    SUMMARY["checks"] = {"passed": len(CHECKS) - len(failed),
                         "total": len(CHECKS), "failed": failed}
    with open(os.path.join(DATA, "capture-summary-35.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SUMMARY, fh, indent=2, default=str)
    print("checks: %d/%d passed"
          % (len(CHECKS) - len(failed), len(CHECKS)), flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


# ---------------------------------------------------------------- main

def results_main():
    import sys_measure as sm
    os.environ["HUB_DATA_DIR"] = DATA
    wait_for_measurements()
    headline = pick_headline()
    tasks = {t["id"]: t for t in sm.load_tasks()}
    task = tasks[headline["id"]]
    orig_job = build_store(headline["id"])
    SUMMARY["original_job"] = orig_job

    from hub.engineering import store as _store
    store = _store.Store(AUTONOMY)
    # Copied-chain proof before anything runs on it.
    try:
        from hub.engineering import receipts as _receipts
        outcome = _receipts.verify_all(
            store, os.path.join(AUTONOMY, "regula-data"), orig_job)
        check("copied headline receipts verify",
              not (outcome.get("failures") or [])
              and (outcome.get("total") or 0) > 0,
              "total=%s failures=%s"
              % (outcome.get("total"),
                 (outcome.get("failures") or [])[:1]))
    except Exception as e:
        check("copied headline receipts verify", False, e)

    server_proc = None
    hub_proc = None
    try:
        server_proc, model_id = start_llama()
        SUMMARY["model_id"] = model_id
        seed_waiting_job(store)
        hub_proc = start_hub(model_id, qemu=False)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=CHROME, args=CHROME_ARGS)
            ctx = browser.new_context(
                viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            errors = []
            page.on("pageerror",
                    lambda e: errors.append(str(e)))

            capture_28(page)
            capture_29(page, model_id)
            job_id, _rt, _cap = rerun_headline(
                page, store, task, model_id)
            SUMMARY["rerun_job"] = job_id
            capture_31(page, store, job_id)
            capture_33(page, store, job_id)
            capture_34(page, store, job_id, task)
            capture_35(page, store, model_id, hub_proc)
            hub_proc = None  # capture_35 owns hub lifecycle
            check("no page errors", not errors, errors[:3])
            browser.close()
    finally:
        stop_proc(hub_proc, "hub")
        stop_proc(server_proc, "llama server")
        try:
            store.close()
        except Exception:
            pass

    failed = [n for n, ok in CHECKS if not ok]
    SUMMARY["checks"] = {"passed": len(CHECKS) - len(failed),
                         "total": len(CHECKS), "failed": failed}
    with open(os.path.join(DATA, "capture-summary.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SUMMARY, fh, indent=2, default=str)
    write_state("Capture session finished. Checks %d/%d passed. "
                "Failed: %s. Summary: %s/capture-summary.json"
                % (len(CHECKS) - len(failed), len(CHECKS),
                   failed, DATA))
    print("checks: %d/%d passed"
          % (len(CHECKS) - len(failed), len(CHECKS)), flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "ui"
    if phase == "ui":
        sys.exit(ui_main())
    elif phase == "ui-resume":
        sys.exit(ui_resume_main())
    elif phase == "ui-35":
        sys.exit(ui_35_main())
    elif phase == "ui-35-frame":
        sys.exit(ui_35_frame_main())
    elif phase == "results":
        sys.exit(results_main())
    print("unknown phase %r; choose ui|results" % phase)
    sys.exit(2)
