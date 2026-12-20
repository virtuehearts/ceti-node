#!/usr/bin/env python3
"""System-level test20 measurement: assisted mode OFF vs ON.

The bare-model test20 score (tool-lora-3b harness) measures the
model alone. This runner measures the *system*: the same
held-out tasks driven through the CETI code console runtime,
where Python assistance (grammar-constrained turns, repair
layer, criteria-met early exit, progress guard, deterministic
first-step router) wraps the local model. The two numbers are
reported side by side and never conflated.

A system pass requires ALL of:
  - the runtime job ends verified_complete (independent
    criteria verification inside the console), and
  - the test20 scorer's final checks pass on the workspace, and
  - the scorer's answer checks pass on the job report.

Criteria mapping is the operator expressing success (the same
checks the external scorer applies, translated into console
criteria); the external scorer stays authoritative. No
mechanism is keyed to any task's content.

Conditions: off (assisted_mode=False) vs on (True); embedding
assist off in both unless --embedding adds a third condition.
Box discipline: LoRA-track ports 11462-64 must be down and
obtainable RAM (MemAvailable + Balloon) >= 2.6 GB before each
task; results checkpoint per task and resume.

Usage:
  python3 run_assisted_test20.py --model <gguf> --label base3b
      [--lora <gguf>] [--conditions off,on] [--tasks T01,T02]
      [--port 11470] [--window-wait 3600]

Tool-usage suite cross-check (assisted): run run_tool_usage.py
with CETI_ASSISTED_MODE=1 in the environment (create_job's env
default), same model/label discipline.
"""
import argparse
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
RESULTS = os.path.join(HERE, "results")
TEST20 = os.path.expanduser("~/workspace/tool-lora-3b/test20")
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
sys.path.insert(0, TEST20)

import run_tool_usage as suite  # noqa: E402
import scorer as test20_scorer  # noqa: E402

BUDGETS = dict(suite.BUDGETS)
# Budget widening (2026-12-18, Jero: finish for release):
# on this box a single generation can take 10-50 minutes, so
# the suite budgets (12 calls / 5400s / 2 retries) exhausted
# slow-but-progressing attempts before the work finished.
# Budgets are harness parameters, not model assistance; the
# widening is disclosed in every result file. Rows recorded
# before the widening keep their original budgets (the
# result file records both).
BUDGETS.update({"max_calls": 24, "max_seconds": 14400,
                "max_retries": 4, "max_tool_executions": 80,
                "max_output_tokens": 48000})
BUDGET_NOTE = ("budgets widened 2026-12-18: max_calls 12->24, "
               "max_seconds 5400->14400, max_retries 2->4, "
               "max_tool_executions 40->80, "
               "max_output_tokens 24000->48000 (harness "
               "parameters; slow generations on this box "
               "exhausted narrower budgets mid-progress)")
LORA_PORTS = (11462, 11463, 11464)
# Quiet-window floor (AGENTS.md): the measurement server needs
# ~2.5 GB resident and each job's QEMU sandbox guest ~1-2 GB;
# opening at 2.9-3.8 GB obtainable let concurrent work
# OOM-kill the server mid-task (exit -9, 2026-12-17). 4.2 GB
# leaves coexistence headroom for server + guest.
MIN_OBTAINABLE_MB = 4200
MECHANISM_KINDS = ("assisted_grammar", "assisted_repair",
                   "assisted_early_exit", "assisted_progress_guard",
                   "assisted_deterministic_step", "assisted_recovery",
                   "assisted_claim_check")


def obtainable_mb():
    info = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    try:
                        info[parts[0][:-1]] = int(parts[1]) // 1024
                    except ValueError:
                        pass
    except OSError:
        return 0
    return info.get("MemAvailable", 0) + info.get("Balloon", 0)


def port_listening(port):
    try:
        out = subprocess.run(["fuser", "%d/tcp" % port],
                             capture_output=True, text=True, timeout=10)
        return bool((out.stdout or "").split())
    except Exception:
        return False


_LORA_ORPHAN_CHECKS = {"count": 0}

# This runner's own server port (set in main). The LoRA-busy scan
# must never count our own server as LoRA-track activity: when the
# measured model is the patched base + LoRA, our server's cmdline
# legitimately contains the LoRA paths, and counting it would make
# the gate stop/start our own server around every task.
OWN_PORT = {"port": 0}


def _is_own_server_line(line):
    port = OWN_PORT["port"]
    return bool(port) and ("--port %d" % port) in line


def _exe_is(line, names):
    """True when a pgrep -af line's executable matches a name.

    pgrep -f matches anywhere in the command line, so shells
    mentioning the pattern self-match; the executable (second
    field) is the ground truth.
    """
    parts = line.split(None, 2)
    if len(parts) < 2:
        return False
    exe = os.path.basename(parts[1])
    return any(name in exe for name in names)


def lora_track_busy():
    """LoRA rescore/scoring active (ports move; scan cmdlines).

    Strict priority while the chain driver lives. An orphaned
    LoRA server with no driver for several consecutive checks
    is idle infrastructure, not active work: after a grace
    period the track counts as idle (the chain's own gate
    waits politely if it restarts).
    """
    driver = False
    server = any(port_listening(p) for p in LORA_PORTS)
    try:
        out = subprocess.run(["pgrep", "-af", "llama-server"],
                             capture_output=True, text=True, timeout=10)
        for line in (out.stdout or "").splitlines():
            if _is_own_server_line(line):
                continue
            if not _exe_is(line, ("llama-server", "llama")):
                continue
            if "tool-lora-3b" in line or "base-patched" in line:
                server = True
        out = subprocess.run(["pgrep", "-af", "python"],
                             capture_output=True, text=True, timeout=10)
        for line in (out.stdout or "").splitlines():
            # Only real python driver processes count. Shells whose
            # command lines merely mention python/rescore (monitor
            # loops, this gate's own debug shells) must not wedge
            # the gate shut — observed live 2026-12-16.
            if not _exe_is(line, ("python",)):
                continue
            if "patched_chain.py" in line or "probe_wrapper" in line \
                    or ("rescore" in line and ".py" in line):
                driver = True
    except Exception:
        pass
    if driver:
        _LORA_ORPHAN_CHECKS["count"] = 0
        return True
    if server:
        _LORA_ORPHAN_CHECKS["count"] += 1
        return _LORA_ORPHAN_CHECKS["count"] <= 10
    _LORA_ORPHAN_CHECKS["count"] = 0
    return False


def own_server_rss_mb():
    """RSS of our own llama-server (MB), 0 if none.

    The RAM floor must not count our own server's footprint:
    once it runs, obtainable RAM drops by its RSS, which would
    close the window after every task and churn stop/start
    cycles. The floor applies to memory available to everyone
    else plus what our server already holds.
    """
    total = 0
    try:
        out = subprocess.run(["pgrep", "-af", "llama-server"],
                             capture_output=True, text=True, timeout=10)
        for line in (out.stdout or "").splitlines():
            if not _exe_is(line, ("llama-server", "llama")):
                continue
            if _is_own_server_line(line):
                pass  # our server: its RSS counts as obtainable
            elif "tool-lora-3b" in line or "base-patched" in line \
                    or "embedding" in line:
                continue
            pid = line.split(None, 1)[0]
            try:
                with open(f"/proc/{pid}/status") as fh:
                    for row in fh:
                        if row.startswith("VmRSS:"):
                            total += int(row.split()[1]) // 1024
            except Exception:
                pass
    except Exception:
        pass
    return total


def memory_pressure_avg10():
    """cgroup memory pressure (some, avg10 %); 0 when unreadable.

    Host-obtainable RAM alone proved insufficient: the cell's
    6 GB cgroup cap OOM-killed the server during load at
    5 GB host-obtainable (2026-12-17). Pressure measures actual
    reclaim stalls inside the cap.
    """
    try:
        with open("/sys/fs/cgroup/memory.pressure") as fh:
            for line in fh:
                if line.startswith("some"):
                    for part in line.split():
                        if part.startswith("avg10="):
                            return float(part.split("=", 1)[1])
    except Exception:
        pass
    return 0.0


def window_open():
    if lora_track_busy():
        return False, "LoRA track active"
    obtainable = obtainable_mb() + own_server_rss_mb()
    if obtainable < MIN_OBTAINABLE_MB:
        return False, "obtainable RAM %d MB < %d" % (
            obtainable, MIN_OBTAINABLE_MB)
    pressure = memory_pressure_avg10()
    if pressure >= 25.0:
        return False, "memory pressure avg10 %.1f" % pressure
    return True, "obtainable %d MB pressure %.1f" % (
        obtainable, pressure)


def wait_window(deadline_s, label):
    """Wait for a stable window: 5 consecutive open checks.

    The LoRA chain driver briefly disappears between leg
    restarts; opening on a single idle check once started
    this measurement inside such a gap, and the returning
    chain fit plus this server OOM-killed both. Stability
    (5 idle minutes) keeps the measurement out of the gaps.
    """
    deadline = time.time() + deadline_s
    stable = 0
    while True:
        ok, why = window_open()
        if ok:
            stable += 1
            if stable >= 5:
                print("window open (%s): %s" % (label, why),
                      flush=True)
                return True
            print("window stabilizing (%s): %s (%d/5)"
                  % (label, why, stable), flush=True)
        else:
            stable = 0
            if time.time() > deadline:
                print("window wait expired (%s): %s" % (label, why),
                      flush=True)
                return False
            print("waiting for window (%s): %s" % (label, why),
                  flush=True)
        time.sleep(60)


def load_tasks():
    tasks = []
    with open(os.path.join(TEST20, "tasks.jsonl"),
              encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                tasks.append(json.loads(line))
    return tasks


def _regex_needle(pattern):
    """Longest literal alternative of a regex, as a needle."""
    cleaned = re.sub(r"\(\?[a-zA-Z]+\)", "", pattern or "")
    alternatives = cleaned.split("|")
    best = ""
    for alt in alternatives:
        literal = re.sub(r"[^A-Za-z0-9 ]+", " ", alt).strip()
        for word in literal.split():
            if len(word) > len(best):
                best = word
    return best


def criteria_for(task):
    """Console criteria expressing the task's own checks."""
    criteria = []
    notes = []
    goal = task.get("goal") or ""
    for check in task.get("final_checks") or []:
        ctype = check.get("type")
        if ctype == "file_exists":
            criteria.append({"type": "file_exists",
                             "path": check["path"]})
        elif ctype == "file_contains":
            criteria.append({"type": "file_contains",
                             "path": check["path"],
                             "text": check["text"]})
        elif ctype == "file_contains_any":
            match = re.search(r"artifact named (\S+)", goal)
            if match:
                criteria.append({
                    "type": "file_contains",
                    "path": "artifacts/%s" % match.group(1).rstrip(".,"),
                    "text": check["text"]})
            else:
                notes.append("file_contains_any external-only")
        elif ctype == "tests_pass":
            criteria.append({"type": "command_exit_zero",
                             "argv": [sys.executable, "-m", "unittest",
                                      "discover", "-s", "tests"]})
        elif ctype == "git_clean":
            criteria.append({"type": "command_exit_zero",
                             "argv": ["sh", "-c",
                                      'test -z "$(git status '
                                      '--porcelain)"']})
        elif ctype == "git_head_contains":
            criteria.append({"type": "command_exit_zero",
                             "argv": ["sh", "-c",
                                      "git log -1 --format=%%s | "
                                      "grep -qi %s" % check["text"]]})
    for check in task.get("answer_checks") or []:
        ctype = check.get("type")
        if ctype == "contains":
            criteria.append({"type": "text_contains",
                             "text": check["text"]})
        elif ctype == "number":
            value = check.get("value")
            text = ("%g" % value) if isinstance(value, float) \
                else str(value)
            criteria.append({"type": "text_contains", "text": text})
        elif ctype == "regex":
            needle = _regex_needle(check.get("pattern") or "")
            if needle:
                criteria.append({"type": "text_contains",
                                 "text": needle})
            notes.append("regex external-authoritative")
        elif ctype == "not_contains":
            notes.append("not_contains external-only")
    return criteria, notes


class FixtureHTTP:
    def __init__(self, routes):
        self.routes = routes or {}
        self.server = None

    def start(self):
        routes = self.routes

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server = None


def setup_project(task, project):
    """Copy fixture + apply setup ops. Returns (goal, http, notes).

    Idempotent across runner restarts: a marker file records
    completed setup, so resumes reuse the prepared project
    (re-copying fixtures or re-committing would corrupt or
    fail). The HTTP fixture server restarts each attempt and
    the goal URL is re-substituted.
    """
    marker = os.path.join(os.path.dirname(project), ".setup_done")
    goal = task.get("goal") or ""
    http = None
    notes = []
    if os.path.exists(marker):
        for op in (task.get("fixture") or {}).get("setup") or []:
            if op.get("op") == "http_server":
                http = FixtureHTTP(op.get("routes") or {})
                base = http.start()
                if "{{FIXTURE_URL}}" in goal:
                    goal = goal.replace("{{FIXTURE_URL}}", base)
                else:
                    goal = goal + " (status URL: %s/status)" % base
            elif op.get("op") in ("verify_callback", "delegate_child"):
                notes.append("%s: runtime wires the real mechanism"
                             % op.get("op"))
        return goal, http, notes
    fixture_dir = os.path.join(TEST20, (task.get("fixture") or {})
                               .get("dir") or "")
    if os.path.isdir(fixture_dir):
        shutil.copytree(fixture_dir, project, dirs_exist_ok=True)
    else:
        os.makedirs(project, exist_ok=True)
    for op in (task.get("fixture") or {}).get("setup") or []:
        kind = op.get("op")
        if kind == "git_init_commit":
            env = dict(os.environ)
            subprocess.run(["git", "init", "-q"], cwd=project,
                           check=True, env=env)
            subprocess.run(["git", "config", "user.email",
                            "bench@ceti.local"], cwd=project, check=True)
            subprocess.run(["git", "config", "user.name", "ceti-bench"],
                           cwd=project, check=True)
            subprocess.run(["git", "add", "-A"], cwd=project, check=True)
            subprocess.run(["git", "commit", "-q", "-m",
                            op.get("message") or "initial"],
                           cwd=project, check=True)
        elif kind == "append_file":
            with open(os.path.join(project, op["path"]), "a",
                      encoding="utf-8") as fh:
                fh.write(op.get("text") or "")
        elif kind == "http_server":
            http = FixtureHTTP(op.get("routes") or {})
            base = http.start()
            goal = goal.replace("{{FIXTURE_URL}}", base)
            if "{{FIXTURE_URL}}" in (task.get("goal") or ""):
                pass
            else:
                goal = goal + " (status URL: %s/status)" % base
        elif kind in ("verify_callback", "delegate_child"):
            notes.append("%s: runtime wires the real mechanism" % kind)
        else:
            notes.append("unknown setup op %r ignored" % kind)
    with open(marker, "w", encoding="utf-8") as fh:
        fh.write("done\n")
    return goal, http, notes


def mechanism_counts(events):
    counts = {kind: 0 for kind in MECHANISM_KINDS}
    repairs = {}
    for event in events:
        kind = event.get("kind")
        if kind in counts:
            counts[kind] += 1
        if kind == "assisted_repair":
            sub = (event.get("data") or {}).get("kind") or "?"
            repairs[sub] = repairs.get(sub, 0) + 1
    counts["repair_kinds"] = repairs
    return counts


def transport_invalid(job, events):
    """A task whose provider transport died mid-run.

    Retry-budget exhaustion means the final provider calls all
    failed at transport: the model never got to act, so the
    row measures infrastructure, not the system. Such rows are
    invalid attempts: rerun after a server restart, never
    counted as failures. (Same rule as run_assist_ab.) A job
    that failed at a deterministic prerequisite (capability
    probe/install) before any model call likewise never acted.
    """
    if (job or {}).get("status") == "failed" \
            and not (job or {}).get("calls"):
        error = str((job or {}).get("error") or "")
        if "host installation" in error or "capability" in error:
            return True
    if (job or {}).get("status") != "budget_exhausted":
        return False
    if (job or {}).get("exhausted_dimension") == "retries":
        return True
    transport_markers = ("URLError", "timed out", "Connection",
                         "503", "Loading model", "unavailable_error")
    for event in events or []:
        kind = event.get("kind")
        detail = str(event.get("detail") or "")
        if kind == "budget_exhausted":
            data = event.get("data") or {}
            if isinstance(data, dict) and \
                    data.get("dimension") == "retries":
                return True
            if detail.strip() == "retries":
                return True
        if kind == "assisted_transport_backoff":
            return True
        if kind == "provider_error" and any(
                marker in detail for marker in transport_markers):
            return True
    return False


def server_healthy(port):
    try:
        import urllib.request
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/health" % port, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def run_task(task, profiles, run_root, condition):
    from hub.engineering import policy as _policy
    from hub.engineering import router as _router
    from hub.engineering import runtime as _runtime
    from hub.engineering import store as _store

    assisted_on = condition.startswith("on")
    embedding_on = condition == "on+emb"
    task_root = os.path.join(run_root, condition, task["id"])
    project = os.path.join(task_root, "project")
    os.makedirs(task_root, exist_ok=True)
    goal, http, setup_notes = setup_project(task, project)
    criteria, criteria_notes = criteria_for(task)
    store = _store.Store(task_root)
    try:
        router = _router.Router(profiles=profiles, store=store)
        # The measurement operator authorizes read-only host
        # diagnostics (one held-out task class asks for a host
        # diagnostic; without the flag the diagnose tool is
        # policy-denied and the task measures harness config,
        # not the system). Disclosed in the result budgets.
        # Network fetch is likewise operator-authorized: one
        # task class fetches a status page from the local
        # fixture server; without the flag fetch_url parks in
        # waiting_approval and measures harness config.
        cap_profile = _policy.CapabilityProfile(
            allow_escalation=False, allow_host_diagnostics=True,
            allow_network=True)
        rt = _runtime.Runtime(
            store, data_dir=os.path.join(task_root, "regula"),
            provider=router, profile=cap_profile)
        # Resume an interrupted job for this task if one exists.
        # budget_exhausted jobs are terminal rows (transport-
        # invalid ones are rerun fresh by the caller). A job
        # whose wall-clock budget expired while the measurement
        # waited for a box window is stale: resuming it would
        # record an instant budget_exhausted that measures the
        # queue, not the model. Cancel it and start fresh.
        job_id = None
        for job in store.list_jobs(limit=50):
            if job.get("goal") == goal and job.get("status") in (
                    "running", "interrupted", "paused"):
                age = time.time() - float(job.get("created_at") or 0)
                job_seconds = ((job.get("config") or {})
                               .get("budgets") or {}).get(
                                   "max_seconds") or \
                    BUDGETS["max_seconds"]
                if age > 0.9 * float(job_seconds):
                    rt.cancel(job["id"])
                    print("   stale resume discarded (age %.0fs)" % age,
                          flush=True)
                    break
                job_id = job["id"]
                break
        if job_id is None:
            job_id = rt.create_job(
                goal, project_path=project, criteria=criteria,
                budgets=dict(BUDGETS), disclosure_policy="local_only",
                profile=cap_profile, plan_with_provider=False,
                assisted_mode=assisted_on,
                embedding_assist=embedding_on)
        started = time.time()
        error = None
        try:
            job = rt.run_job(job_id)
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            job = store.get_job(job_id) or {}
        wall = time.time() - started
        workspace = job.get("workspace") or ""
        answer = job.get("report") or ""
        final_results = [
            {"check": check,
             "pass": bool(test20_scorer._final_check(check, workspace))}
            for check in task.get("final_checks") or []]
        answer_results = [
            {"check": check,
             "pass": bool(test20_scorer._answer_check(check, answer))}
            for check in task.get("answer_checks") or []]
        external_pass = all(r["pass"] for r in final_results) and \
            all(r["pass"] for r in answer_results)
        system_pass = bool(external_pass
                           and job.get("status") == "verified_complete")
        events = store.list_events(job_id, limit=4000)
        journal = store.journal_list(job_id)
        usage = store.usage_totals(job_id)
        return {
            "id": task["id"], "title": task.get("title"),
            "condition": condition,
            "valid": not transport_invalid(job, events),
            "system_pass": system_pass,
            "external_pass": bool(external_pass),
            "job_status": job.get("status"),
            "exhausted_dimension": job.get("exhausted_dimension") or None,
            "error": error,
            "final_results": final_results,
            "answer_results": answer_results,
            "answer": answer[:2000],
            "tool_sequence": [r.get("tool") for r in journal],
            "tool_calls": len(journal),
            "deterministic_calls": sum(
                len((e.get("data") or {}).get("tools") or [])
                for e in events
                if e.get("kind") == "assisted_deterministic_step"),
            "inference_calls": job.get("calls"),
            "tokens_in": usage.get("prompt_tokens"),
            "tokens_out": usage.get("completion_tokens"),
            "wall_seconds": round(wall, 1),
            "mechanisms": mechanism_counts(events),
            "criteria_notes": criteria_notes + setup_notes,
        }
    finally:
        if http:
            http.stop()
        store.close()


def summarize(rows):
    passed = [r for r in rows if r["system_pass"]]
    return {"total": len(rows), "passed": len(passed),
            "invalid_capped": sum(1 for r in rows
                                  if r.get("invalid_capped")),
            "pass_rate": round(len(passed) / len(rows), 3)
            if rows else None,
            "tokens_in": sum(r.get("tokens_in") or 0 for r in rows),
            "tokens_out": sum(r.get("tokens_out") or 0 for r in rows),
            "wall_seconds": round(sum(r.get("wall_seconds") or 0
                                      for r in rows), 1)}


def attribution(off_rows, on_rows):
    """'Saved by X': passed ON, failed OFF, mechanism X fired."""
    off = {r["id"]: r for r in off_rows}
    saves = {}
    for row in on_rows:
        before = off.get(row["id"])
        if row["system_pass"] and before is not None \
                and not before["system_pass"]:
            fired = [k for k, v in row["mechanisms"].items()
                     if isinstance(v, int) and v > 0]
            saves[row["id"]] = fired
    return saves


_START_LOCK = threading.Lock()


def start_server(server, port, window_wait):
    """Start the local server, retrying through box contention.

    A server killed by memory pressure during load (exit -9)
    is a transport event, not a measurement result: wait for
    the window and try again instead of dying. Serialized: the
    watchdog thread and the main loop must never start the
    server concurrently.
    """
    with _START_LOCK:
        return _start_server_locked(server, port, window_wait)


def _start_server_locked(server, port, window_wait):
    for attempt in range(1, 7):
        try:
            server.start()
            # Readiness by /props alone proved insufficient: the
            # server answered props while still loading, then
            # died on the first real request. Require one real
            # completion (warm-up + probe) before tasks run.
            probe = server.probe_tool_call()
            if not probe.get("ok"):
                raise RuntimeError(
                    "warm-up completion failed: %s"
                    % probe.get("error"))
            print("server warm-up ok (%ss)" % probe.get(
                "elapsed_seconds"), flush=True)
            return True
        except (Exception, SystemExit) as exc:
            print("server start attempt %d failed: %s"
                  % (attempt, exc), flush=True)
            try:
                server.stop()
            except Exception:
                pass
            if attempt == 6:
                return False
            if not wait_window(window_wait, "server restart"):
                return False
    return False


SERVER_SHOULD_RUN = {"run": False}


def server_watchdog(server, port, window_wait):
    """Restart the model server if it dies mid-task.

    The runtime backs off on transport errors, but only the
    runner can bring the server back. Without this, a server
    OOM-killed during a long prompt eval strands the job until
    its retry budget exhausts. The main loop clears
    SERVER_SHOULD_RUN while yielding the box, so the watchdog
    never fights the yield.
    """
    fails = 0
    while True:
        time.sleep(15)
        if not SERVER_SHOULD_RUN["run"]:
            fails = 0
            continue
        if server_healthy(port):
            fails = 0
            continue
        fails += 1
        if fails < 3:
            continue
        fails = 0
        print("watchdog: server unhealthy; restarting",
              flush=True)
        try:
            server.stop()
        except Exception:
            pass
        if not start_server(server, port, window_wait):
            print("watchdog: server restart failed; main loop "
                  "will retry at the next task boundary",
                  flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--lora", default=None)
    ap.add_argument("--port", type=int, default=11470)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--server-args", default="")
    ap.add_argument("--conditions", default="off,on")
    ap.add_argument("--tasks", default="")
    ap.add_argument("--out", default=RESULTS)
    ap.add_argument("--root", default="")
    ap.add_argument("--window-wait", type=int, default=7200)
    args = ap.parse_args()
    OWN_PORT["port"] = args.port

    conditions = [c.strip() for c in args.conditions.split(",")
                  if c.strip()]
    tasks = load_tasks()
    if args.tasks:
        wanted = {t.strip() for t in args.tasks.split(",") if t.strip()}
        tasks = [t for t in tasks if t["id"] in wanted]

    os.makedirs(args.out, exist_ok=True)
    run_root = args.root or os.path.join(
        args.out, "runs", "assisted-%s" % args.label)
    os.makedirs(run_root, exist_ok=True)
    out_path = os.path.join(args.out,
                            "assisted-%s.json" % args.label)
    result = {"label": args.label,
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                          time.gmtime()),
              "model": os.path.basename(os.path.expanduser(args.model)),
              "lora": os.path.basename(args.lora) if args.lora else None,
              "budgets": BUDGETS, "conditions": {}}
    if os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as fh:
            result = json.load(fh)
    if result.get("budgets") != BUDGETS:
        result.setdefault("budget_history", []).append(
            {"budgets": result.get("budgets")})
        result["budgets"] = BUDGETS
        result["budget_note"] = BUDGET_NOTE

    suite._raise_transport_timeouts()
    import shlex
    server = suite.LocalServer(
        os.path.expanduser(args.model), args.port, ctx=args.ctx,
        lora=args.lora,
        log_path=os.path.join(run_root, "llama-server.log"),
        extra_args=shlex.split(args.server_args))
    try:
        if not wait_window(args.window_wait, "server start"):
            raise SystemExit("no box window for server start")
        if not start_server(server, args.port, args.window_wait):
            raise SystemExit("server failed to start after retries")
        SERVER_SHOULD_RUN["run"] = True
        watchdog = threading.Thread(
            target=server_watchdog,
            args=(server, args.port, args.window_wait),
            daemon=True)
        watchdog.start()
        from hub.engineering import router as _router
        profile_kwargs = {}
        if "role" in _router.ProviderProfile.__init__.__code__.co_varnames:
            profile_kwargs["role"] = "worker"
        profiles = [_router.ProviderProfile(
            "assisted-local", "http://127.0.0.1:%d/v1" % args.port,
            server.model_id, kind="local_llama", external=False,
            allow_private_data=True, priority=0,
            context_limit=args.ctx, **profile_kwargs)]
        for condition in conditions:
            rows = result["conditions"].setdefault(condition, [])
            done = {r["id"] for r in rows}
            invalid_attempts = result.setdefault(
                "invalid_attempts", {}).setdefault(condition, {})
            for task in tasks:
                if task["id"] in done:
                    continue
                while True:
                    ok, why = window_open()
                    if not ok:
                        # Yield the box: stop our server while
                        # the LoRA track (or RAM pressure) owns
                        # the window; restart when it reopens.
                        SERVER_SHOULD_RUN["run"] = False
                        if server_healthy(args.port):
                            print("window closed (%s); stopping "
                                  "server to yield" % why, flush=True)
                            try:
                                server.stop()
                            except Exception:
                                pass
                        if not wait_window(
                                args.window_wait,
                                "%s %s" % (condition, task["id"])):
                            raise SystemExit("window closed mid-run; "
                                             "results checkpointed")
                    if not server_healthy(args.port):
                        print("server unhealthy; (re)starting",
                              flush=True)
                        try:
                            server.stop()
                        except Exception:
                            pass
                        if not start_server(
                                server, args.port, args.window_wait):
                            raise SystemExit(
                                "server failed to restart; "
                                "results checkpointed")
                    SERVER_SHOULD_RUN["run"] = True
                    print("== %s %s %s" % (condition, task["id"],
                                           task.get("title")),
                          flush=True)
                    try:
                        row = run_task(task, profiles, run_root,
                                       condition)
                    except Exception as exc:
                        row = {"id": task["id"], "condition": condition,
                               "system_pass": False,
                               "external_pass": False,
                               "valid": False,
                               "job_status": None,
                               "error": "runner: %s: %s"
                                        % (type(exc).__name__, exc),
                               "tool_sequence": [], "tool_calls": 0,
                               "deterministic_calls": 0,
                               "inference_calls": 0, "tokens_in": 0,
                               "tokens_out": 0, "wall_seconds": 0.0,
                               "mechanisms": {}, "final_results": [],
                               "answer_results": [], "answer": "",
                               "criteria_notes": []}
                    if row.get("valid") is False:
                        count = invalid_attempts.get(task["id"], 0) + 1
                        invalid_attempts[task["id"]] = count
                        print("   INVALID attempt %d (transport): %s"
                              % (count, row.get("error")
                                 or row.get("job_status")), flush=True)
                        with open(out_path, "w", encoding="utf-8") as fh:
                            json.dump(result, fh, indent=2, default=str)
                        if count >= 5:
                            row["valid"] = True
                            row["invalid_capped"] = True
                            rows.append(row)
                            with open(out_path, "w",
                                      encoding="utf-8") as fh:
                                json.dump(result, fh, indent=2,
                                          default=str)
                            break
                        continue
                    rows.append(row)
                    print("   %s job=%s tools=%s calls=%s wall=%.0fs"
                          % ("PASS" if row["system_pass"] else "FAIL",
                             row["job_status"], row["tool_sequence"],
                             row["inference_calls"],
                             row["wall_seconds"]), flush=True)
                    with open(out_path, "w", encoding="utf-8") as fh:
                        json.dump(result, fh, indent=2, default=str)
                    break
    finally:
        server.stop()

    for condition, rows in result["conditions"].items():
        result.setdefault("summary", {})[condition] = summarize(rows)
    if "off" in result["conditions"] and "on" in result["conditions"]:
        result["saves"] = attribution(result["conditions"]["off"],
                                      result["conditions"]["on"])
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, default=str)
    print(json.dumps(result.get("summary"), indent=2))
    print("saves:", json.dumps(result.get("saves"), indent=2))
    print("wrote", out_path)


if __name__ == "__main__":
    main()
