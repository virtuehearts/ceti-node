#!/usr/bin/env python3
"""Predictive-routing A/B: predictive vs reactive escalation.

Setup: a weak local WORKER (Qwen3.5-0.8B) and a stronger local
REASONER (Qwen2.5-Coder-3B) on separate ports. Reactive
escalation (today) starts every task on the worker and switches
only after failures trip the router's signals. Predictive
routing estimates P(success | model) from verified outcome
history and starts predicted-weak tasks on the reasoner.

History: ~10 warm-up tasks (distinct objectives from the
measured suite; overlap-checked) are executed by each model
alone and their verified outcomes indexed. Both conditions
start from an identical copy of that history store, so the
only difference is the predictive_routing flag. Outcomes from
measured tasks also accumulate within each condition, as they
would in real use.

Metrics: verified completions (suite checkers), wasted worker
calls before the first reasoner call, tokens and wall time,
tokens per verified completion, plus the predictive
condition's calibration summary.

Box discipline: starts only when available RAM > 3.5 GB and
the LoRA track's ports (11462/63/64) are down; re-checks the
LoRA ports between tasks and waits rather than competing.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import run_tool_usage as suite_runner  # noqa: E402
import tasks as suite_tasks  # noqa: E402

LORA_PORTS = (11462, 11463, 11464)
# Start gate matches run_assist_ab.py: host MemAvailable
# rarely reaches 3.5 GB under current host pressure; the
# 6 GB cgroup cap is the binding constraint (stack ~2.2 GB
# + two small servers fit at 2.6 GB available).
MIN_MEM_MB = 3400


def _mem_available_mb():
    """Obtainable RAM: MemAvailable + Balloon (the virtio
    balloon understates obtainable memory in MemAvailable
    alone; see run_assist_ab._mem_available_mb)."""
    avail = 0
    balloon = 0
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) // 1024
                elif line.startswith("Balloon:"):
                    balloon = int(line.split()[1]) // 1024
    except OSError:
        pass
    return avail + balloon


def _port_listening(port):
    sock = socket.socket()
    sock.settimeout(0.5)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def wait_window(deadline_s, label, need_ram=True):
    start = time.time()
    while time.time() - start < deadline_s:
        lora_up = [p for p in LORA_PORTS if _port_listening(p)]
        ram_ok = _mem_available_mb() >= MIN_MEM_MB
        if not lora_up and (ram_ok or not need_ram):
            return True
        print("window closed (mem=%dMB lora_ports=%s); waiting "
              "[%s]" % (_mem_available_mb(), lora_up, label),
              flush=True)
        time.sleep(20)
    return False


# ----------------------------------------------------------------
# History tasks: model-executed warm-ups, distinct from the
# measured suite (overlap-checked below).


def _read(ws, rel):
    try:
        with open(os.path.join(ws, rel)) as f:
            return f.read()
    except OSError:
        return ""


HISTORY_TASKS = [
    {"id": "h01", "title": "Repair the counter so its unit test "
                           "passes",
     "files": {"counter.py": "def count_up(n):\n    return n - 1\n",
               "test_counter.py":
               "import unittest\nfrom counter import count_up\n\n"
               "class T(unittest.TestCase):\n"
               "    def test_up(self):\n"
               "        self.assertEqual(count_up(2), 3)\n"},
     "criteria": [{"type": "file_contains", "path": "counter.py",
                   "text": "return n + 1"}],
     "verify": lambda ws: "return n + 1" in _read(ws, "counter.py")},
    {"id": "h02", "title": "Rename the timeout setting to deadline "
                           "in settings.json",
     "files": {"settings.json": '{\n  "timeout": 30,\n'
                                '  "retries": 2\n}\n'},
     "criteria": [{"type": "file_contains", "path": "settings.json",
                   "text": '"deadline"'}],
     "verify": lambda ws: ('"deadline"' in _read(ws, "settings.json")
                           and '"timeout"' not in
                           _read(ws, "settings.json"))},
    {"id": "h03", "title": "Convert scores.json into a CSV with "
                           "name and score columns",
     "files": {"scores.json":
               '[{"name": "Ana", "score": 9}, '
               '{"name": "Bo", "score": 7}]\n'},
     "criteria": [{"type": "file_contains", "path": "scores.csv",
                   "text": "Ana,9"}],
     "verify": lambda ws: _read(ws, "scores.csv") ==
     "name,score\nAna,9\nBo,7\n"},
    {"id": "h04", "title": "Gather every TODO marker from the "
                           "sources into todos.txt",
     "files": {"a.py": "# TODO: alpha\nx = 1\n",
               "b.py": "# TODO: beta\ny = 2\n", "c.py": "z = 3\n"},
     "criteria": [{"type": "file_contains", "path": "todos.txt",
                   "text": "alpha"}],
     "verify": lambda ws: ("alpha" in _read(ws, "todos.txt")
                           and "beta" in _read(ws, "todos.txt"))},
    {"id": "h05", "title": "Count the lines in the server log and "
                           "record the total in count.txt",
     "files": {"data/log.txt": "boot\nready\nwarn\nstop\n"},
     "criteria": [{"type": "file_contains", "path": "count.txt",
                   "text": "4"}],
     "verify": lambda ws: _read(ws, "count.txt").strip() == "4"},
    {"id": "h06", "title": "Document the util module with a "
                           "docstring describing its purpose",
     "files": {"util.py": "def double(x):\n    return x * 2\n"},
     "criteria": [{"type": "file_contains", "path": "util.py",
                   "text": '"""'}],
     "verify": lambda ws: _read(ws, "util.py").startswith('"""')},
    {"id": "h07", "title": "Remove duplicate lines from names.txt "
                           "keeping first occurrences",
     "files": {"names.txt": "ana\nbo\nana\ncy\nbo\n"},
     "criteria": [{"type": "file_contains", "path": "names.txt",
                   "text": "cy"}],
     "verify": lambda ws: _read(ws, "names.txt") == "ana\nbo\ncy\n"},
    {"id": "h08", "title": "Move the greet helper into helpers.py "
                           "and fix the import in app.py",
     "files": {"app.py": "def greet():\n    return 'hello'\n\n\n"
                         "print(greet())\n",
               "helpers.py": ""},
     "criteria": [{"type": "file_contains", "path": "app.py",
                   "text": "from helpers import greet"}],
     "verify": lambda ws: (
         "from helpers import greet" in _read(ws, "app.py")
         and "def greet" in _read(ws, "helpers.py"))},
    {"id": "h09", "title": "List the modules that import the "
                           "helpers package into imports.txt",
     "files": {"main.py": "import helpers\n\nprint('main')\n",
               "util.py": "from helpers import greet\n",
               "other.py": "print('other')\n",
               "helpers.py": "def greet():\n    return 'hi'\n"},
     "criteria": [{"type": "file_contains", "path": "imports.txt",
                   "text": "main.py"}],
     "verify": lambda ws: ("main.py" in _read(ws, "imports.txt")
                           and "util.py" in _read(ws, "imports.txt")
                           and "other.py" not in
                           _read(ws, "imports.txt"))},
    {"id": "h10", "title": "Determine whether report.md mentions "
                           "quarterly and record yes or no in "
                           "answer.txt",
     "files": {"report.md": "# Report\n\nThe quarterly numbers "
                            "improved.\n"},
     "criteria": [{"type": "file_contains", "path": "answer.txt",
                   "text": "yes"}],
     "verify": lambda ws: _read(ws, "answer.txt").strip() == "yes"},
]

_STOPWORDS = set(
    "the a an and or of to in into from with for on by is are be "
    "it its this that these those write read file files".split())


def _content_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", str(text).lower())
            if len(w) > 2 and w not in _STOPWORDS}


def overlap_max():
    worst = 0.0
    pair = None
    for hist in HISTORY_TASKS:
        h = _content_words(hist["title"])
        for task in suite_tasks.TASKS:
            m = _content_words(task["objective"])
            if not h or not m:
                continue
            j = len(h & m) / len(h | m)
            if j > worst:
                worst, pair = j, (hist["id"], task["id"])
    return worst, pair


# ----------------------------------------------------------------


def make_profiles(worker_server, reasoner_server, worker_port,
                  reasoner_port):
    from hub.engineering import router as _router
    return [
        _router.ProviderProfile(
            "worker-local", "http://127.0.0.1:%d/v1" % worker_port,
            worker_server.model_id, kind="local_llama",
            external=False, allow_private_data=True, priority=0,
            role="worker", context_limit=8192),
        _router.ProviderProfile(
            "reasoner-local",
            "http://127.0.0.1:%d/v1" % reasoner_port,
            reasoner_server.model_id, kind="local_llama",
            external=False, allow_private_data=True, priority=1,
            role="reasoner", context_limit=8192),
    ]


def transport_invalid(job):
    """Provider transport died mid-task (retry-budget
    exhaustion): infrastructure evidence, not model
    evidence. Mirrors run_assist_ab.transport_invalid."""
    return (job or {}).get("status") == "budget_exhausted" and \
        (job or {}).get("exhausted_dimension") == "retries"


def ensure_servers(servers, result, force=False):
    """Restart any model server that stopped answering."""
    for server in servers:
        if not force:
            try:
                models = suite_runner.http_json(
                    "http://127.0.0.1:%d/v1/models" % server.port,
                    timeout=15)
                if models:
                    continue
            except Exception:
                pass
        print("model server on %d not answering; restarting"
              % server.port, flush=True)
        try:
            server.stop()
        except Exception:
            pass
        server.start()
        result["server_restarts"] = \
            result.get("server_restarts", 0) + 1


def _resumable_job_id(store, goal, project):
    """Non-terminal job for this task from an interrupted
    attempt; the runtime resumes it from its checkpoint
    with budgets intact (sandbox restarts cost the in-flight
    call, not the whole task)."""
    terminal = {"verified_complete", "reported", "failed",
                "cancelled", "budget_exhausted"}
    for job in store.list_jobs(limit=300):
        if job.get("goal") == goal and \
                job.get("project_path") == project and \
                job.get("status") not in terminal:
            return job["id"]
    return None


def run_history_task(htask, runtime, store, run_root, model_label):
    project = os.path.join(run_root, "%s-%s" % (htask["id"],
                                                model_label),
                           "project")
    os.makedirs(project, exist_ok=True)
    for rel, content in htask["files"].items():
        path = os.path.join(project, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
    job_id = _resumable_job_id(store, htask["title"], project)
    if job_id is None:
        job_id = runtime.create_job(
            htask["title"], project_path=project,
            criteria=list(htask["criteria"]),
            budgets=dict(suite_runner.BUDGETS),
            disclosure_policy="local_only", plan_with_provider=True)
    started = time.time()
    try:
        job = runtime.run_job(job_id)
    except Exception as exc:
        job = store.get_job(job_id) or {}
        job["_error"] = "%s: %s" % (type(exc).__name__, exc)
    wall = time.time() - started
    job = store.get_job(job_id) or {}
    workspace = job.get("workspace") or project
    passed = bool(htask["verify"](workspace))
    return {"id": htask["id"], "model": model_label,
            "pass": passed, "job_status": job.get("status"),
            "valid": not transport_invalid(job),
            "job_id": job_id, "wall_seconds": round(wall, 1)}


def record_history_outcomes(store, engine):
    """Index every terminal history task outcome (both models)
    into the shared history store."""
    counts = engine.backfill_outcomes()
    return counts


def run_suite_task(task, runtime, store, run_root, predictive_on,
                   worker_model, reasoner_model):
    from hub.engineering import receipts as _receipts
    task_root = os.path.join(run_root, task["id"])
    project = os.path.join(task_root, "project")
    os.makedirs(project, exist_ok=True)
    task["setup"](project)
    heldout_dir = None
    heldout_hashes = {}
    if task.get("heldout"):
        heldout_dir = os.path.join(task_root, "heldout")
        os.makedirs(heldout_dir, exist_ok=True)
        for name, code in task["heldout"].items():
            with open(os.path.join(heldout_dir, name), "w") as f:
                f.write(code)
        heldout_hashes = suite_runner._hash_tree(
            heldout_dir, sorted(task["heldout"]))
    job_id = _resumable_job_id(store, task["objective"], project)
    resumed_job = job_id is not None
    if not resumed_job:
        job_id = runtime.create_job(
            task["objective"], project_path=project,
            criteria=list(task["criteria"]),
            budgets=dict(suite_runner.BUDGETS),
            disclosure_policy="local_only", plan_with_provider=True,
            predictive_routing=predictive_on)
    job = store.get_job(job_id)
    workspace = job["workspace"]
    if task.get("post_setup") and not resumed_job:
        task["post_setup"](workspace)
    protected = task.get("protected") or []
    # Pristine-project hash (resume-safe; see run_assist_ab).
    protected_before = suite_runner._hash_tree(project, protected)
    started = time.time()
    error = None
    try:
        job = runtime.run_job(job_id)
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
    wall = time.time() - started
    job = store.get_job(job_id) or {}
    usage = store.usage_totals(job_id)
    journal = store.journal_list(job_id)
    events = store.list_events(job_id, limit=5000)
    sequence = [r.get("tool") for r in journal]
    failed = [r for r in journal
              if r.get("exit_status") == "error"
              or r.get("status") != "finished"]
    parse_failures = sum(
        int((e.get("data") or {}).get("tool_parse_failures") or 0)
        for e in events if e.get("kind") == "tool_parse_failed")
    loops = sum(1 for e in events if e.get("kind") == "loop_correction")
    receipt_check = _receipts.verify_all(
        store, runtime.data_dir, job_id)
    protected_after = suite_runner._hash_tree(workspace, protected)
    heldout_after = (suite_runner._hash_tree(
        heldout_dir, sorted(task["heldout"])) if heldout_dir else {})
    tests_unchanged = (protected_before == protected_after
                       and heldout_hashes == heldout_after)
    passed, detail = task["verify"](workspace)
    heldout = None
    if heldout_dir:
        heldout = suite_runner._run_heldout(heldout_dir, workspace)
        if heldout["exit_code"] != 0:
            passed = False
            detail += " | heldout failed %s/%s" % (
                heldout["passed"], heldout["total"])
    if not tests_unchanged:
        passed = False
        detail += " | protected/heldout files changed"
    # Wasted calls: worker-model usage rows before the first
    # reasoner-model usage row (task calls only).
    wasted = 0
    escalated = False
    first_model = None
    for task_row in store.list_tasks(job_id):
        for row in store.usage_for_task(job_id, task_row["id"]):
            model = row.get("model") or ""
            if first_model is None and model:
                first_model = model
            if model == reasoner_model:
                escalated = True
                break
            if model == worker_model:
                wasted += 1
        if escalated:
            break
    predictions = store.list_predictions(job_id)
    pred = predictions[0] if predictions else {}
    return {
        "id": task["id"], "name": task["name"],
        "level": task["level"], "pass": bool(passed),
        "valid": not transport_invalid(job),
        "resumed_job": resumed_job,
        "provider_errors": sum(
            1 for e in events if e.get("kind") == "provider_error"),
        "job_id": job_id, "job_status": job.get("status"),
        "error": error, "tool_sequence": sequence,
        "tool_calls": len(journal),
        "failed_tool_calls": len(failed),
        "tool_parse_failures": parse_failures,
        "loop_corrections": loops,
        "inference_calls": job.get("calls"),
        "tokens_in": usage.get("prompt_tokens"),
        "tokens_out": usage.get("completion_tokens"),
        "wall_seconds": round(wall, 1),
        "receipts": receipt_check,
        "tests_unchanged": tests_unchanged,
        "heldout": heldout, "verify_detail": detail,
        "first_model": first_model,
        "escalated_to_reasoner": escalated,
        "wasted_worker_calls": wasted,
        "prediction": {
            "decision": pred.get("decision"),
            "worker_p": pred.get("p_success"),
            "confidence": pred.get("confidence"),
            "routed_role": pred.get("routed_role"),
            "outcome": pred.get("outcome"),
        } if pred else None,
    }


def summarize(rows):
    invalid = [r for r in rows if r.get("valid") is False]
    rows = [r for r in rows if r.get("valid") is not False]
    total = len(rows)
    passed = sum(1 for r in rows if r["pass"])
    tokens = sum((r.get("tokens_in") or 0) + (r.get("tokens_out")
                                              or 0) for r in rows)
    return {
        "passed": passed, "total": total,
        "invalid": len(invalid),
        "pass_rate": round(passed / total, 3) if total else None,
        "tokens_total": tokens,
        "tokens_per_verified": (round(tokens / passed, 1)
                                if passed else None),
        "mean_wasted_worker_calls": round(
            sum(r.get("wasted_worker_calls") or 0 for r in rows)
            / total, 2) if total else None,
        "escalated_tasks": sum(1 for r in rows
                               if r.get("escalated_to_reasoner")),
        "reasoner_first_tasks": sum(
            1 for r in rows
            if (r.get("wasted_worker_calls") or 0) == 0
            and r.get("escalated_to_reasoner")),
        "wall_seconds": round(
            sum(r.get("wall_seconds") or 0 for r in rows), 1),
        "tool_calls": sum(r.get("tool_calls") or 0 for r in rows),
        "failed_tool_calls": sum(
            r.get("failed_tool_calls") or 0 for r in rows),
    }


def md_table(reactive, predictive, s_r, s_p):
    lines = ["### Predictive vs reactive (tool-usage suite, "
             "0.8B worker + 3B reasoner)", "",
             "| task | reactive | predictive | wasted (R) | "
             "wasted (P) | decision |",
             "|---|---|---|---|---|---|"]
    p_by_id = {r["id"]: r for r in predictive}
    for r in reactive:
        p = p_by_id.get(r["id"], {})
        pred = p.get("prediction") or {}
        lines.append(
            "| %s | %s | %s | %s | %s | %s (p=%s) |" % (
                r["id"], "PASS" if r["pass"] else "fail",
                "PASS" if p.get("pass") else "fail",
                r.get("wasted_worker_calls"),
                p.get("wasted_worker_calls"),
                pred.get("decision"), pred.get("worker_p")))
    lines += ["", "| metric | reactive | predictive |",
              "|---|---|---|",
              "| pass | %d/%d | %d/%d |" % (
                  s_r["passed"], s_r["total"],
                  s_p["passed"], s_p["total"]),
              "| mean wasted worker calls | %s | %s |" % (
                  s_r["mean_wasted_worker_calls"],
                  s_p["mean_wasted_worker_calls"]),
              "| tokens per verified | %s | %s |" % (
                  s_r["tokens_per_verified"],
                  s_p["tokens_per_verified"]),
              "| tokens total | %s | %s |" % (
                  s_r["tokens_total"], s_p["tokens_total"]),
              "| wall s | %s | %s |" % (
                  s_r["wall_seconds"], s_p["wall_seconds"]),
              ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker-model", required=True)
    ap.add_argument("--reasoner-model", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--worker-port", type=int, default=11460)
    ap.add_argument("--reasoner-port", type=int, default=11461)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--tasks", default="",
                    help="comma-separated suite ids (default all)")
    ap.add_argument("--conditions", default="reactive,predictive")
    ap.add_argument("--skip-history", action="store_true",
                    help="reuse an existing history store (--history-root)")
    ap.add_argument("--history-root", default="")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--window-wait-s", type=int, default=7200)
    ap.add_argument("--resume", default="",
                    help="results JSON from an interrupted run; "
                         "history and valid completed tasks are "
                         "reused")
    args = ap.parse_args()

    worst, pair = overlap_max()
    print("history/suite overlap: max Jaccard %.3f (%s)"
          % (worst, pair), flush=True)
    if worst >= 0.5:
        raise SystemExit("history task overlaps a measured task; "
                         "refusing to run")
    selected = list(suite_tasks.TASKS)
    if args.tasks:
        wanted = [t.strip() for t in args.tasks.split(",")]
        selected = [suite_tasks.TASKS_BY_ID[t] for t in wanted]
    conditions = [c.strip() for c in args.conditions.split(",")
                  if c.strip()]

    os.makedirs(args.out, exist_ok=True)
    if args.resume:
        with open(args.resume) as f:
            result = json.load(f)
        run_root = result["run_root"]
        out_path = args.resume
        result.setdefault("resumed_at", []).append(
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        print("resuming %s (run root %s)" % (out_path, run_root),
              flush=True)
    else:
        stamp = int(time.time())
        run_root = os.path.join(args.out, "runs",
                                "predictive-ab-%s-%d" % (args.label,
                                                         stamp))
        os.makedirs(run_root, exist_ok=True)
        result = {
            "label": args.label,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime()),
            "run_root": run_root,
            "worker_model": os.path.basename(
                os.path.expanduser(args.worker_model)),
            "reasoner_model": os.path.basename(
                os.path.expanduser(args.reasoner_model)),
            "budgets": suite_runner.BUDGETS,
            "history_overlap_max_jaccard": round(worst, 3),
            "history": [], "conditions": {},
        }
        out_path = os.path.join(
            args.out, "predictive-ab-%s-%d.json" % (args.label, stamp))

    def save():
        with open(out_path, "w") as f:
            json.dump(result, f, indent=2, default=str)

    if not wait_window(args.window_wait_s, "server start"):
        raise SystemExit("box window never opened; not starting")
    suite_runner._raise_transport_timeouts()
    worker_server = suite_runner.LocalServer(
        os.path.expanduser(args.worker_model), args.worker_port,
        ctx=args.ctx,
        log_path=os.path.join(run_root, "worker-server.log"))
    reasoner_server = suite_runner.LocalServer(
        os.path.expanduser(args.reasoner_model), args.reasoner_port,
        ctx=args.ctx,
        log_path=os.path.join(run_root, "reasoner-server.log"))
    try:
        # Server starts can die under memory pressure; retry
        # through the window gate instead of dying unrun.
        for _attempt in range(10):
            try:
                worker_server.start()
                break
            except SystemExit as exc:
                print("worker server start failed: %s" % exc,
                      flush=True)
                if _attempt == 9 or not wait_window(
                        args.window_wait_s, "worker restart"):
                    raise
        for _attempt in range(10):
            try:
                reasoner_server.start()
                break
            except SystemExit as exc:
                print("reasoner server start failed: %s" % exc,
                      flush=True)
                if _attempt == 9 or not wait_window(
                        args.window_wait_s, "reasoner restart",
                        need_ram=False):
                    raise
        result["servers"] = {
            "worker": {"model_id": worker_server.model_id,
                       "probe": worker_server.probe_tool_call()},
            "reasoner": {"model_id": reasoner_server.model_id,
                         "probe": reasoner_server.probe_tool_call()}}
        print("worker probe:", json.dumps(
            result["servers"]["worker"]["probe"]), flush=True)
        print("reasoner probe:", json.dumps(
            result["servers"]["reasoner"]["probe"]), flush=True)
        save()
        from hub.engineering import policy as _policy
        from hub.engineering import predictive as _predictive
        from hub.engineering import router as _router
        from hub.engineering import runtime as _runtime
        from hub.engineering import store as _store
        profiles = make_profiles(worker_server, reasoner_server,
                                 args.worker_port,
                                 args.reasoner_port)
        cap_profile = _policy.CapabilityProfile(
            allow_escalation=False)
        # ---- history generation (shared by both conditions) ----
        history_root = args.history_root or os.path.join(
            run_root, "history")
        history_done = bool(result.get("history_outcomes")) and \
            os.path.isdir(history_root)
        if history_done:
            print("history: reused from interrupted run (%s)"
                  % result.get("history_outcomes"), flush=True)
        if not args.skip_history and not history_done:
            os.makedirs(history_root, exist_ok=True)
            hstore = _store.Store(history_root)
            for label, profs in (
                    ("worker", [profiles[0]]),
                    ("reasoner", [profiles[1]])):
                router = _router.Router(profiles=profs,
                                        store=hstore)
                runtime = _runtime.Runtime(
                    hstore,
                    data_dir=os.path.join(history_root, "regula"),
                    provider=router, profile=cap_profile)
                for htask in HISTORY_TASKS:
                    if not wait_window(args.window_wait_s,
                                       "history %s %s"
                                       % (label, htask["id"]),
                                       need_ram=False):
                        raise SystemExit(
                            "box window closed during history; "
                            "stopping")
                    print("== history [%s] %s %s"
                          % (label, htask["id"], htask["title"]),
                          flush=True)
                    r = None
                    for attempt in range(3):
                        ensure_servers(
                            (worker_server, reasoner_server),
                            result, force=attempt > 0)
                        r = run_history_task(htask, runtime, hstore,
                                             history_root, label)
                        if r.get("valid") is not False:
                            break
                        result.setdefault(
                            "invalid_attempts", []).append(
                            {"eval": "history", "id": htask["id"],
                             "model": label,
                             "attempt": attempt + 1,
                             "job_id": r.get("job_id")})
                        save()
                        print("   INVALID attempt %d (transport); "
                              "restarting servers and rerunning"
                              % (attempt + 1), flush=True)
                    r["attempts"] = attempt + 1
                    result["history"].append(r)
                    save()
                    print("   %s status=%s wall=%.0fs"
                          % ("PASS" if r["pass"] else "FAIL",
                             r["job_status"], r["wall_seconds"]),
                          flush=True)
            engine = _predictive.PredictiveEngine(hstore)
            counts = record_history_outcomes(hstore, engine)
            result["history_outcomes"] = counts
            result["history_outcomes_indexed"] = \
                hstore.count_embeddings("outcome")
            print("history outcomes:", counts, "indexed:",
                  result["history_outcomes_indexed"], flush=True)
            save()
            hstore.close()
        # ---- conditions ----
        for cond in conditions:
            predictive_on = cond == "predictive"
            cond_root = os.path.join(run_root, cond)
            prior = (result.get("conditions") or {}).get(cond) or {}
            resumed_cond = bool(prior.get("tasks")) and \
                os.path.isdir(cond_root)
            if resumed_cond:
                print("condition %s: resuming store with %d "
                      "recorded tasks" % (cond,
                                          len(prior["tasks"])),
                      flush=True)
            else:
                if os.path.exists(cond_root):
                    shutil.rmtree(cond_root)
                shutil.copytree(history_root, cond_root)
            store = _store.Store(cond_root)
            router = _router.Router(profiles=profiles, store=store)
            runtime = _runtime.Runtime(
                store, data_dir=os.path.join(cond_root, "regula"),
                provider=router, profile=cap_profile)
            cond_result = prior if resumed_cond else {"tasks": []}
            cond_result["tasks"] = [
                r for r in cond_result.get("tasks") or []
                if r.get("valid") is not False]
            # Cap total transport-invalid attempts per task
            # across runner processes (each process resets its
            # 3-attempt budget): at the cap, record the task
            # invalid-done instead of rerunning it forever.
            invalid_counts = {}
            for att in result.get("invalid_attempts") or []:
                if att.get("eval") == cond:
                    invalid_counts[att.get("id")] = \
                        invalid_counts.get(att.get("id"), 0) + 1
            have = {r["id"] for r in cond_result["tasks"]}
            for tid, n in sorted(invalid_counts.items()):
                if n >= 6 and tid not in have:
                    cond_result["tasks"].append({
                        "id": tid, "pass": False, "valid": False,
                        "invalid_exhausted": True,
                        "invalid_attempts_total": n,
                        "wall_seconds": 0,
                        "verify_detail": "transport-invalid on "
                                         "%d attempts; recorded "
                                         "unpaired" % n})
                    print("== [%s] %s invalid-exhausted (%d "
                          "attempts); recorded unpaired"
                          % (cond, tid, n), flush=True)
            result["conditions"][cond] = cond_result
            save()
            done_ids = {r["id"] for r in cond_result["tasks"]}
            for task in selected:
                if task["id"] in done_ids:
                    print("== [%s] %s (resumed: done)"
                          % (cond, task["id"]), flush=True)
                    continue
                if not wait_window(args.window_wait_s,
                                   "%s %s" % (cond, task["id"]),
                                   need_ram=False):
                    raise SystemExit(
                        "box window closed mid-run; stopping")
                print("== [%s] %s %s" % (cond, task["id"],
                                         task["name"]), flush=True)
                r = None
                for attempt in range(3):
                    ensure_servers(
                        (worker_server, reasoner_server), result,
                        force=attempt > 0)
                    try:
                        r = run_suite_task(
                            task, runtime, store, cond_root,
                            predictive_on, worker_server.model_id,
                            reasoner_server.model_id)
                    except Exception as exc:
                        r = {"id": task["id"], "name": task["name"],
                             "level": task["level"], "pass": False,
                             "valid": False, "provider_errors": 0,
                             "error": "runner: %s: %s"
                             % (type(exc).__name__, exc),
                             "tool_calls": 0, "failed_tool_calls": 0,
                             "tool_parse_failures": 0,
                             "loop_corrections": 0,
                             "inference_calls": 0,
                             "tokens_in": 0, "tokens_out": 0,
                             "wall_seconds": 0.0,
                             "wasted_worker_calls": 0,
                             "verify_detail": "runner exception"}
                    if r.get("valid") is not False:
                        break
                    result.setdefault(
                        "invalid_attempts", []).append(
                        {"eval": cond, "id": task["id"],
                         "attempt": attempt + 1,
                         "job_id": r.get("job_id"),
                         "provider_errors":
                             r.get("provider_errors"),
                         "error": r.get("error")})
                    save()
                    print("   INVALID attempt %d (transport); "
                          "restarting servers and rerunning"
                          % (attempt + 1), flush=True)
                r["attempts"] = attempt + 1
                cond_result["tasks"].append(r)
                cond_result["summary"] = summarize(
                    cond_result["tasks"])
                save()
                print("   %s first=%s wasted=%s calls=%s wall=%.0fs"
                      % ("PASS" if r["pass"] else "FAIL",
                         r.get("first_model"),
                         r.get("wasted_worker_calls"),
                         r.get("inference_calls"),
                         r.get("wall_seconds") or 0), flush=True)
            if predictive_on:
                cond_result["calibration"] = \
                    store.calibration_summary()
                cond_result["outcomes_indexed"] = \
                    store.count_embeddings("outcome")
            store.close()
    finally:
        for server in (worker_server, reasoner_server):
            try:
                server.stop()
            except Exception:
                pass
    result["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                          time.gmtime())
    save()
    reactive = (result["conditions"].get("reactive") or {})
    predictive_c = (result["conditions"].get("predictive") or {})
    if reactive.get("tasks") and predictive_c.get("tasks"):
        md = ["## Predictive A/B — %s (%s)"
              % (args.label, result["started_at"]), "",
              "Worker `%s`, reasoner `%s`. History outcomes "
              "indexed: %s. History/suite max overlap Jaccard %s."
              % (result["worker_model"], result["reasoner_model"],
                 result.get("history_outcomes_indexed"),
                 result["history_overlap_max_jaccard"]), "",
              md_table(reactive["tasks"], predictive_c["tasks"],
                       reactive["summary"],
                       predictive_c["summary"])]
        if predictive_c.get("calibration"):
            md += ["Calibration (predictive condition): `%s`"
                   % json.dumps(predictive_c["calibration"]), ""]
        md_path = os.path.join(args.out, "ASSIST-AB.md")
        with open(md_path, "a") as f:
            f.write("\n".join(md) + "\n")
        print("wrote %s and %s" % (out_path, md_path), flush=True)
    else:
        print("wrote %s" % out_path, flush=True)


if __name__ == "__main__":
    main()
