#!/usr/bin/env python3
"""Embedding-assist A/B measurement (OFF vs ON) through the CETI
runtime.

Conditions share everything except the embedding_assist job flag:
same model server, same budgets, same seeded bank of verified
procedures + failure records (present in both conditions' stores;
with the flag off nothing reads it). Tasks run against a shared
store per condition, so verified procedures accumulate across
tasks exactly as they would in real console use.

Two evals:
- the branch tool-usage suite (benchmarks/tool-usage/tasks.py),
  scored by its own checkers;
- a runtime-driven test20 variant: the LoRA track's held-out
  tasks (~/workspace/tool-lora-3b/test20) executed as console
  jobs and scored post-hoc by that track's scorer (pure
  functions of task + transcript + workspace). The LoRA harness
  itself bypasses the runtime context assembly, so the variant
  is the honest way to measure a runtime feature on test20;
  criteria are derived from each task's final_checks so the
  runtime verify loop behaves as it does for real jobs.

Box discipline: measurement starts only when available RAM
exceeds 3.5 GB and the LoRA track's ports (11462/63/64) are
down; the gate re-checks between tasks and waits (bounded)
rather than competing for the box.
"""
import argparse
import hashlib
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

TEST20_DIR = os.path.expanduser("~/workspace/tool-lora-3b/test20")
LORA_PORTS = (11462, 11463, 11464)
# Start gate on obtainable RAM (MemAvailable + Balloon; see
# _mem_available_mb). The binding constraint is the 6 GB
# cgroup cap: stack (~2.2 GB) + this server (~3.1 GB RSS
# measured) fits when ~3.0 GB is obtainable. LoRA ports
# down remains the priority gate.
MIN_MEM_MB = 3000

# ----------------------------------------------------------------
# Box gating


def _mem_available_mb():
    """Obtainable RAM: MemAvailable + Balloon.

    This VM's virtio balloon holds up to ~5.2 GB, so
    MemAvailable alone understates what allocation can
    actually obtain (verified by controlled probe: balloon
    deflates to 0 under pressure). Gating on MemAvailable
    alone made windows unreachable while memory was in fact
    obtainable; the binding limit is the 6 GB cgroup cap,
    which stack + one 3B server fits."""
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


def window_open():
    if _mem_available_mb() < MIN_MEM_MB:
        return False
    return not any(_port_listening(p) for p in LORA_PORTS)


def wait_window(deadline_s, label, need_ram=True,
                min_ram_mb=MIN_MEM_MB):
    start = time.time()
    while time.time() - start < deadline_s:
        lora_up = [p for p in LORA_PORTS if _port_listening(p)]
        ram_ok = _mem_available_mb() >= min_ram_mb
        if not lora_up and (ram_ok or not need_ram):
            return True
        print("window closed (mem=%dMB lora_ports=%s); waiting "
              "[%s]" % (_mem_available_mb(), lora_up,
                        label), flush=True)
        # Short poll: available RAM peaks briefly between
        # other tracks' server cycles (observed 3549-3572 MB
        # against the 3584 MB gate); a 60 s poll misses them.
        time.sleep(20)
    return False


# ----------------------------------------------------------------
# Seed bank: verified warm-up trajectories + failure records.
# Objectives are deliberately distinct from every measured task
# (checked by content-word overlap below).


def _read(ws, rel):
    try:
        with open(os.path.join(ws, rel)) as f:
            return f.read()
    except OSError:
        return ""


WARMUPS = [
    {
        "title": "Count the lines in the server log and record "
                 "the total",
        "files": {"data/log.txt": "boot\nready\nwarn\nstop\n"},
        "steps": [
            ("read_file", {"path": "data/log.txt"}),
            ("run_python", {"code": "print(sum(1 for _ in "
                                    "open('data/log.txt')))"}),
            ("write_file", {"path": "count.txt", "content": "4\n"}),
        ],
        "verify": lambda ws: _read(ws, "count.txt").strip() == "4",
    },
    {
        "title": "Rename the timeout setting to deadline in "
                 "settings.json",
        "files": {"settings.json": '{\n  "timeout": 30,\n'
                                   '  "retries": 2\n}\n'},
        "steps": [
            ("read_file", {"path": "settings.json"}),
            ("edit_file", {"path": "settings.json",
                           "old_text": '"timeout"',
                           "new_text": '"deadline"'}),
        ],
        "verify": lambda ws: ('"deadline"' in _read(ws, "settings.json")
                              and '"timeout"' not in
                              _read(ws, "settings.json")),
    },
    {
        "title": "List the modules that import the helpers "
                 "package",
        "files": {"main.py": "import helpers\n\nprint('main')\n",
                  "util.py": "from helpers import greet\n",
                  "other.py": "print('other')\n",
                  "helpers.py": "def greet():\n    return 'hi'\n"},
        "steps": [
            ("search_code", {"pattern": "helpers"}),
            ("write_file", {"path": "imports.txt",
                            "content": "main.py\nutil.py\n"}),
        ],
        "verify": lambda ws: ("main.py" in _read(ws, "imports.txt")
                              and "util.py" in
                              _read(ws, "imports.txt")
                              and "other.py" not in
                              _read(ws, "imports.txt")),
    },
    {
        "title": "Repair the counter so its unit test passes",
        "files": {"counter.py": "def count_up(n):\n"
                                "    return n - 1\n",
                  "test_counter.py":
                  "import unittest\nfrom counter import count_up\n\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_up(self):\n"
                  "        self.assertEqual(count_up(2), 3)\n"},
        "steps": [
            ("read_file", {"path": "counter.py"}),
            ("run_tests", {}),
            ("edit_file", {"path": "counter.py",
                           "old_text": "return n - 1",
                           "new_text": "return n + 1"}),
            ("run_tests", {}),
        ],
        "verify": lambda ws: "return n + 1" in _read(ws, "counter.py"),
    },
    {
        "title": "Convert scores.json into a CSV with name and "
                 "score columns",
        "files": {"scores.json":
                  '[{"name": "Ana", "score": 9}, '
                  '{"name": "Bo", "score": 7}]\n'},
        "steps": [
            ("read_file", {"path": "scores.json"}),
            ("run_python", {"code":
                            "import json\n"
                            "rows=json.load(open('scores.json'))\n"
                            "print('name,score')\n"
                            "for r in rows: print(r['name'], r['score'])"}),
            ("write_file", {"path": "scores.csv",
                            "content": "name,score\nAna,9\nBo,7\n"}),
        ],
        "verify": lambda ws: _read(ws, "scores.csv") ==
        "name,score\nAna,9\nBo,7\n",
    },
    {
        "title": "Gather every TODO marker from the sources into "
                 "todos.txt",
        "files": {"a.py": "# TODO: alpha\nx = 1\n",
                  "b.py": "# TODO: beta\ny = 2\n",
                  "c.py": "z = 3\n"},
        "steps": [
            ("search_code", {"pattern": "TODO"}),
            ("write_file", {"path": "todos.txt",
                            "content": "a.py: TODO: alpha\n"
                                       "b.py: TODO: beta\n"}),
        ],
        "verify": lambda ws: ("alpha" in _read(ws, "todos.txt")
                              and "beta" in _read(ws, "todos.txt")),
    },
    {
        "title": "Document the util module with a docstring",
        "files": {"util.py": "def double(x):\n    return x * 2\n"},
        "steps": [
            ("read_file", {"path": "util.py"}),
            ("edit_file", {"path": "util.py",
                           "old_text": "def double(x):",
                           "new_text": '"""Small numeric helpers."""\n'
                                       "\n\ndef double(x):"}),
        ],
        "verify": lambda ws: _read(ws, "util.py").startswith('"""'),
    },
    {
        "title": "Remove duplicate lines from names.txt keeping "
                 "first occurrences",
        "files": {"names.txt": "ana\nbo\nana\ncy\nbo\n"},
        "steps": [
            ("read_file", {"path": "names.txt"}),
            ("run_python", {"code":
                            "seen=[]\n"
                            "for line in open('names.txt'):\n"
                            "    line=line.strip()\n"
                            "    if line not in seen: seen.append(line)\n"
                            "print(seen)"}),
            ("write_file", {"path": "names.txt",
                            "content": "ana\nbo\ncy\n"}),
        ],
        "verify": lambda ws: _read(ws, "names.txt") == "ana\nbo\ncy\n",
    },
    {
        "title": "Determine whether report.md mentions quarterly "
                 "and record yes or no",
        "files": {"report.md": "# Report\n\nThe quarterly numbers "
                               "improved.\n"},
        "steps": [
            ("search_code", {"pattern": "quarterly"}),
            ("write_file", {"path": "answer.txt", "content": "yes\n"}),
        ],
        "verify": lambda ws: _read(ws, "answer.txt").strip() == "yes",
    },
    {
        "title": "Move the greet helper into helpers.py and fix "
                 "the import in app.py",
        "files": {"app.py": "def greet():\n    return 'hello'\n\n\n"
                            "print(greet())\n",
                  "helpers.py": ""},
        "steps": [
            ("read_file", {"path": "app.py"}),
            ("write_file", {"path": "helpers.py",
                            "content": "def greet():\n"
                                       "    return 'hello'\n"}),
            ("edit_file", {"path": "app.py",
                           "old_text": "def greet():\n"
                                       "    return 'hello'",
                           "new_text": "from helpers import greet"}),
        ],
        "verify": lambda ws: (
            "from helpers import greet" in _read(ws, "app.py")
            and "def greet" in _read(ws, "helpers.py")),
    },
]

FAILURE_SEEDS = [
    {"title": "Update the banner greeting text",
     "reason": "edit_file failed: old_text not found (edited "
               "without reading the file first); verification "
               "failed: contains:banner.txt:Welcome aboard",
     "tools": ["edit_file", "edit_file"]},
    {"title": "Make the parser accept empty input",
     "reason": "loop: re-ran the test suite three times "
               "without changing code; budget exhausted before "
               "verification",
     "tools": ["run_tests", "run_tests", "run_tests"]},
    {"title": "Add the missing import to worker.py",
     "reason": "verification failed: tests still failing after "
               "the edit (edited the wrong module)",
     "tools": ["read_file", "edit_file", "run_tests"]},
]

_STOPWORDS = set(
    "the a an and or of to in into from with for on by is are be "
    "it its this that these those write read file files".split())


def _content_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", str(text).lower())
            if len(w) > 2 and w not in _STOPWORDS}


def overlap_report(measured_texts):
    worst = 0.0
    worst_pair = None
    for warm in WARMUPS:
        w = _content_words(warm["title"])
        for text in measured_texts:
            m = _content_words(text)
            if not w or not m:
                continue
            j = len(w & m) / len(w | m)
            if j > worst:
                worst, worst_pair = j, (warm["title"], text[:60])
    return worst, worst_pair


def embedding_preflight(assist, deadline_s):
    """Require a live embedding server before seeding.

    A measurement whose ON condition silently ran with the
    embedding server down would measure nothing. Poll a real
    embed (never /health) until it succeeds or the deadline
    passes; the watchdog restarts the shared server, so a
    bounded wait is the right response to a transient outage.
    Returns (ok, dims)."""
    start = time.time()
    client = assist.client
    while time.time() - start < deadline_s:
        vec = client.embed_one("embedding assist preflight")
        if vec and assist.ensure_tool_embeddings():
            return True, len(vec)
        print("embedding preflight: server not answering "
              "(state=%s failures=%d); waiting"
              % (client.state(), client.failures), flush=True)
        # Step past the client cooldown before retrying.
        time.sleep(65)
    return False, None


def seed_bank(store, assist, run_root):
    """Execute warm-ups for real, verify, record procedures.

    Only verified warm-ups enter the bank; failures are
    recorded as failure seeds. Returns a small report.
    """
    from hub.engineering import store as store_mod
    from hub.engineering.tools import ToolContext, execute_tool
    report = {"procedures": 0, "failures": 0, "skipped": []}
    for i, warm in enumerate(WARMUPS):
        ws = os.path.join(run_root, "seed-ws-%d" % i)
        os.makedirs(ws, exist_ok=True)
        for rel, content in warm["files"].items():
            path = os.path.join(ws, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
        ctx = ToolContext(workspace=ws, store=store,
                          job_id="seed-%d" % i, task_id="seed")
        steps = []
        ok = True
        for tool, args in warm["steps"]:
            result = execute_tool(ctx, tool, dict(args))
            steps.append({
                "tool": tool,
                "args_hash": store_mod.canonical_hash(args),
                "result_hash": hashlib.sha256(
                    store_mod._dumps(result).encode()).hexdigest()})
            if not result.get("ok") and tool not in ("run_tests",):
                ok = False
        if ok and warm["verify"](ws):
            pid = store.add_procedure(warm["title"], steps,
                                      job_id="seed-%d" % i)
            assist.record_procedure(
                {"id": pid, "title": warm["title"], "steps": steps,
                 "job_id": "seed-%d" % i, "task_id": "seed"})
            report["procedures"] += 1
        else:
            report["skipped"].append(warm["title"])
    for i, fail in enumerate(FAILURE_SEEDS):
        assist.record_failure_record(
            fail["title"], fail["reason"], fail["tools"],
            job_id="seed-fail-%d" % i, task_id="seed-fail-%d" % i)
        report["failures"] += 1
    return report


# ----------------------------------------------------------------
# Suite condition


def _presented_sets(store, job_id):
    """Presented tool sets per task from gating events."""
    presented = {}
    for event in store.list_events(job_id, limit=5000):
        if event.get("kind") != "embedding_assist":
            continue
        data = event.get("data") or {}
        if data.get("phase") == "tool_gating":
            presented[event.get("task_id")] = set(
                data.get("presented") or [])
    return presented


ORIENTATION_TOOLS = {
    "list_files", "read_file", "read_document", "search_code",
    "memory_search", "tool_discovery", "verify_task",
    "git_status", "git_diff", "git_log", "detect_capabilities",
    "run_tests", "run_python", "run_console", "run_command",
}


def _resumable_job_id(store, goal, project):
    """Non-terminal job for this task from an interrupted
    attempt (sandbox restart killed the runner mid-task).

    The runtime's crash recovery resumes such a job from its
    checkpoint with budgets intact, so a restart costs the
    in-flight call, not the whole task. Terminal jobs are
    never resumed (their recorded row stands)."""
    terminal = {"verified_complete", "reported", "failed",
                "cancelled", "budget_exhausted"}
    for job in store.list_jobs(limit=300):
        if job.get("goal") == goal and \
                job.get("project_path") == project and \
                job.get("status") not in terminal:
            return job["id"]
    return None


def run_suite_task(task, runtime, store, run_root, assist_on):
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
            disclosure_policy="local_only",
            plan_with_provider=True, embedding_assist=assist_on)
    job = store.get_job(job_id)
    workspace = job["workspace"]
    if task.get("post_setup") and not resumed_job:
        task["post_setup"](workspace)
    protected = task.get("protected") or []
    # Hash protected files from the pristine project setup,
    # not the workspace: on a resumed job the workspace may
    # already carry partial work, and the unchanged-check
    # must compare against pristine.
    protected_before = suite_runner._hash_tree(project, protected)
    started = time.time()
    error = None
    try:
        job = runtime.run_job(job_id)
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
    wall = time.time() - started
    if resumed_job:
        # Wall time accumulates across run segments; the
        # segment timer alone would understate a resumed
        # task. Budget-status seconds is the accumulated
        # runtime across segments.
        try:
            wall = max(wall, float(
                (store.budget_status(job_id) or {})
                .get("used", {}).get("seconds") or 0))
        except Exception:
            pass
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
    # Assist-specific metrics.
    presented = _presented_sets(store, job_id)
    gated_out_calls = 0
    if assist_on and presented:
        for row in journal:
            allowed = presented.get(row.get("task_id"))
            if allowed is not None and row.get("tool") not in allowed:
                gated_out_calls += 1
    expected = set(task["first_tools"]) | ORIENTATION_TOOLS
    for group in task["key_tools"]:
        expected |= set(group) if isinstance(group, (list, tuple)) \
            else {group}
    off_path = sum(1 for t in sequence if t not in expected)
    guidance_examples = 0
    for e in events:
        if e.get("kind") == "embedding_assist":
            data = e.get("data") or {}
            if data.get("phase") == "task_start":
                guidance_examples = max(
                    guidance_examples,
                    int(data.get("examples") or 0))
    first_tool = sequence[0] if sequence else None
    invalid = transport_invalid(job, events)
    return {
        "id": task["id"], "name": task["name"],
        "level": task["level"], "pass": bool(passed),
        "valid": not invalid,
        "resumed_job": resumed_job,
        "provider_errors": sum(
            1 for e in events if e.get("kind") == "provider_error"),
        "job_id": job_id, "job_status": job.get("status"),
        "error": error, "tool_sequence": sequence,
        "tool_calls": len(journal),
        "failed_tool_calls": len(failed),
        "failed_tools": [r.get("tool") for r in failed],
        "tool_parse_failures": parse_failures,
        "loop_corrections": loops,
        "first_tool": first_tool,
        "first_tool_correct": first_tool in task["first_tools"],
        "key_tools_present": suite_runner._key_tools_present(
            task["key_tools"], sequence),
        "inference_calls": job.get("calls"),
        "tokens_in": usage.get("prompt_tokens"),
        "tokens_out": usage.get("completion_tokens"),
        "wall_seconds": round(wall, 1),
        "receipts": receipt_check,
        "tests_unchanged": tests_unchanged,
        "heldout": heldout,
        "verify_detail": detail,
        "gated_out_calls": gated_out_calls,
        "off_path_calls": off_path,
        "guidance_examples": guidance_examples,
    }


# ----------------------------------------------------------------
# test20 runtime-driven variant


def load_test20():
    tasks = []
    with open(os.path.join(TEST20_DIR, "tasks.jsonl")) as f:
        for line in f:
            if line.strip():
                tasks.append(json.loads(line))
    return tasks


def criteria_from_final_checks(task):
    criteria = []
    for check in task.get("final_checks") or []:
        ctype = check.get("type")
        if ctype == "file_exists":
            criteria.append({"type": "file_exists",
                             "path": check["path"]})
        elif ctype == "file_contains":
            criteria.append({"type": "file_contains",
                             "path": check["path"],
                             "text": check["text"]})
        elif ctype == "tests_pass":
            criteria.append({
                "type": "command_exit_zero",
                "argv": ["python3", "-m", "unittest", "discover"]})
        # git_clean / git_head_contains / file_contains_any have
        # no exact criterion form; the post-hoc scorer decides.
    return criteria


def run_test20_task(task, runtime, store, run_root, assist_on,
                    scorer):
    task_root = os.path.join(run_root, task["id"])
    project = os.path.join(task_root, "project")
    fixture_dir = os.path.join(TEST20_DIR, "fixtures", task["id"])
    if os.path.isdir(fixture_dir):
        shutil.copytree(fixture_dir, project)
    else:
        os.makedirs(project, exist_ok=True)
    budgets = dict(suite_runner.BUDGETS)
    budgets["max_calls"] = 16
    job_id = _resumable_job_id(store, task["goal"], project)
    resumed_job = job_id is not None
    if not resumed_job:
        job_id = runtime.create_job(
            task["goal"], project_path=project,
            criteria=criteria_from_final_checks(task),
            budgets=budgets, disclosure_policy="local_only",
            plan_with_provider=False, embedding_assist=assist_on)
    started = time.time()
    error = None
    try:
        job = runtime.run_job(job_id)
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
        job = store.get_job(job_id) or {}
    wall = time.time() - started
    if resumed_job:
        try:
            wall = max(wall, float(
                (store.budget_status(job_id) or {})
                .get("used", {}).get("seconds") or 0))
        except Exception:
            pass
    job = store.get_job(job_id) or {}
    workspace = job.get("workspace") or project
    transcript = {"messages": job.get("messages") or []}
    tool_score = scorer.tool_only_score(task, transcript)
    full = scorer.full_score(task, transcript, workspace)
    usage = store.usage_totals(job_id)
    journal = store.journal_list(job_id)
    events = store.list_events(job_id, limit=5000)
    parse_failures = sum(
        int((e.get("data") or {}).get("tool_parse_failures") or 0)
        for e in events if e.get("kind") == "tool_parse_failed")
    loops = sum(1 for e in events if e.get("kind") == "loop_correction")
    failed = [r for r in journal
              if r.get("exit_status") == "error"
              or r.get("status") != "finished"]
    presented = _presented_sets(store, job_id)
    gated_out_calls = 0
    if assist_on and presented:
        for row in journal:
            allowed = presented.get(row.get("task_id"))
            if allowed is not None and row.get("tool") not in allowed:
                gated_out_calls += 1
    return {
        "id": task["id"], "category": task.get("category"),
        "pass": bool(full.get("pass")),
        "valid": not transport_invalid(job, events),
        "resumed_job": resumed_job,
        "provider_errors": sum(
            1 for e in events if e.get("kind") == "provider_error"),
        "tool_only_pass": bool(tool_score.get("pass")),
        "tool_score": tool_score, "full_score": full,
        "job_id": job_id, "job_status": job.get("status"),
        "error": error,
        "tool_sequence": [r.get("tool") for r in journal],
        "tool_calls": len(journal),
        "failed_tool_calls": len(failed),
        "tool_parse_failures": parse_failures,
        "loop_corrections": loops,
        "inference_calls": job.get("calls"),
        "tokens_in": usage.get("prompt_tokens"),
        "tokens_out": usage.get("completion_tokens"),
        "wall_seconds": round(wall, 1),
        "gated_out_calls": gated_out_calls,
    }


# ----------------------------------------------------------------
# Summaries


def summarize(rows):
    # Transport-invalid rows (server died mid-task) are not
    # model evidence: rates cover valid rows only, and the
    # invalid count is reported alongside.
    invalid = [r for r in rows if r.get("valid") is False]
    rows = [r for r in rows if r.get("valid") is not False]
    total = len(rows)
    passed = sum(1 for r in rows if r["pass"])
    tool_calls = sum(r.get("tool_calls") or 0 for r in rows)
    failed = sum(r.get("failed_tool_calls") or 0 for r in rows)
    calls = sum(r.get("inference_calls") or 0 for r in rows)
    parse = sum(r.get("tool_parse_failures") or 0 for r in rows)
    off_path = sum(r.get("off_path_calls") or 0 for r in rows)
    return {
        "passed": passed, "total": total,
        "invalid": len(invalid),
        "provider_errors": sum(r.get("provider_errors") or 0
                               for r in rows),
        "pass_rate": round(passed / total, 3) if total else None,
        "tool_calls": tool_calls,
        "failed_call_rate": round(failed / tool_calls, 3)
        if tool_calls else None,
        "off_path_rate": round(off_path / tool_calls, 3)
        if tool_calls else None,
        "malformed_rate": round(parse / calls, 3) if calls else None,
        "loop_tasks": sum(1 for r in rows
                          if (r.get("loop_corrections") or 0) > 0),
        "first_tool_correct_rate": round(
            sum(1 for r in rows if r.get("first_tool_correct"))
            / total, 3) if total and "first_tool_correct" in rows[0]
        else None,
        "key_tools_rate": round(
            sum(1 for r in rows if r.get("key_tools_present"))
            / total, 3) if total and "key_tools_present" in rows[0]
        else None,
        "tokens_in": sum(r.get("tokens_in") or 0 for r in rows),
        "tokens_out": sum(r.get("tokens_out") or 0 for r in rows),
        "wall_seconds": round(
            sum(r.get("wall_seconds") or 0 for r in rows), 1),
        "gated_out_calls": sum(r.get("gated_out_calls") or 0
                               for r in rows),
    }


def md_table(off_rows, on_rows, summary_off, summary_on, title):
    lines = ["### %s" % title, "",
             "| task | OFF | ON | OFF calls | ON calls | "
             "OFF tok in | ON tok in |",
             "|---|---|---|---|---|---|---|"]
    on_by_id = {r["id"]: r for r in on_rows}
    for r in off_rows:
        o = on_by_id.get(r["id"], {})

        def _cell(row):
            if row.get("valid") is False:
                return "INVALID"
            return "PASS" if row.get("pass") else "fail"
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s |" % (
                r["id"], _cell(r), _cell(o),
                r.get("tool_calls"), o.get("tool_calls"),
                r.get("tokens_in"), o.get("tokens_in")))
    lines += ["",
              "| metric | OFF | ON |", "|---|---|---|",
              "| pass | %d/%d | %d/%d |" % (
                  summary_off["passed"], summary_off["total"],
                  summary_on["passed"], summary_on["total"]),
              "| failed-call rate | %s | %s |" % (
                  summary_off["failed_call_rate"],
                  summary_on["failed_call_rate"]),
              "| off-path rate | %s | %s |" % (
                  summary_off.get("off_path_rate"),
                  summary_on.get("off_path_rate")),
              "| malformed rate | %s | %s |" % (
                  summary_off["malformed_rate"],
                  summary_on["malformed_rate"]),
              "| loop tasks | %s | %s |" % (
                  summary_off["loop_tasks"],
                  summary_on["loop_tasks"]),
              "| tokens in | %s | %s |" % (
                  summary_off["tokens_in"], summary_on["tokens_in"]),
              "| wall s | %s | %s |" % (
                  summary_off["wall_seconds"],
                  summary_on["wall_seconds"]),
              "| gated-out calls attempted | %s | %s |" % (
                  summary_off["gated_out_calls"],
                  summary_on["gated_out_calls"]),
              ""]
    return "\n".join(lines)


# ----------------------------------------------------------------


def ensure_server(server, result, force=False,
                  window_wait_s=43200):
    """Restart the model server if it died (OOM under box
    contention killed it once mid-run; a dead server would
    otherwise record URLError retries as task failures).
    force=True restarts unconditionally (after a transport-
    invalid task: the server may answer /v1/models while
    chat calls still fail)."""
    if not force:
        try:
            models = suite_runner.http_json(
                "http://127.0.0.1:%d/v1/models" % server.port,
                timeout=15)
            if models:
                return
        except Exception:
            pass
    print("model server not answering; restarting", flush=True)
    try:
        server.stop()
    except Exception:
        pass
    # A restart can hit the same slow-load failure as the
    # initial start (measured 2026-12-17: model load 320 s
    # under CPU contention vs the suite runner's 300 s ready
    # deadline -> SystemExit killed the whole A/B run
    # mid-ON). Retry through the window gate like the
    # initial start instead of dying with the measurement
    # unrun. Infra patience only: task conditions, budgets,
    # and scoring are unchanged.
    start_attempts = 0
    while True:
        start_attempts += 1
        try:
            server.start()
            break
        except SystemExit as exc:
            print("server restart attempt %d failed: %s"
                  % (start_attempts, exc), flush=True)
            if start_attempts >= 10:
                raise
            if not wait_window(window_wait_s,
                               "server restart"):
                raise SystemExit(
                    "box window never reopened for server "
                    "restart")
    result["server_restarts"] = result.get("server_restarts", 0) + 1
    print("model server restarted (count %d)"
          % result["server_restarts"], flush=True)


def transport_invalid(job, events):
    """A task whose provider transport died mid-run.

    Retry-budget exhaustion (budget_exhausted with the
    retries dimension) means the final provider calls all
    failed at transport: the model never got to act, so the
    row measures infrastructure, not the model. Such rows
    are invalid measurement attempts: rerun after a server
    restart, never counted as model failures."""
    if (job or {}).get("status") != "budget_exhausted":
        return False
    if (job or {}).get("exhausted_dimension") == "retries":
        return True
    for event in events or []:
        if event.get("kind") != "budget_exhausted":
            continue
        data = event.get("data") or {}
        if isinstance(data, dict) and \
                data.get("dimension") == "retries":
            return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--lora", default=None)
    ap.add_argument("--port", type=int, default=11460)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--server-args", default="")
    ap.add_argument("--conditions", default="off,on")
    ap.add_argument("--suite-tasks", default="",
                    help="comma-separated suite ids (default all)")
    ap.add_argument("--test20-tasks", default="",
                    help="comma-separated test20 ids (default all)")
    ap.add_argument("--skip-suite", action="store_true")
    ap.add_argument("--skip-test20", action="store_true")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--window-wait-s", type=int, default=7200)
    ap.add_argument("--resume", default="",
                    help="results JSON from an interrupted run; "
                         "completed tasks are skipped and the "
                         "condition stores are reused")
    args = ap.parse_args()

    conditions = [c.strip() for c in args.conditions.split(",")
                  if c.strip()]
    suite_selected = list(suite_tasks.TASKS)
    if args.suite_tasks:
        wanted = [t.strip() for t in args.suite_tasks.split(",")]
        suite_selected = [suite_tasks.TASKS_BY_ID[t] for t in wanted]
    test20_all = load_test20()
    test20_selected = test20_all
    if args.test20_tasks:
        wanted = [t.strip() for t in args.test20_tasks.split(",")]
        by_id = {t["id"]: t for t in test20_all}
        test20_selected = [by_id[t] for t in wanted]

    measured_texts = [t["objective"] for t in suite_tasks.TASKS]
    measured_texts += [t["goal"] for t in test20_all]
    worst, pair = overlap_report(measured_texts)
    print("seed-bank overlap: max Jaccard %.3f (%s)"
          % (worst, pair), flush=True)
    if worst >= 0.5:
        raise SystemExit("seed bank overlaps a measured task; "
                         "refusing to run")

    os.makedirs(args.out, exist_ok=True)
    model_path = os.path.expanduser(args.model)
    if args.resume:
        # Resume an interrupted run (sandbox restarts kill
        # long measurements): reuse its run root + stores and
        # skip tasks already recorded in the results JSON.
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
                                "assist-ab-%s-%d" % (args.label,
                                                     stamp))
        os.makedirs(run_root, exist_ok=True)
        result = {
            "label": args.label,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime()),
            "run_root": run_root,
            "model": {"path": model_path,
                      "name": os.path.basename(model_path),
                      "sha256": suite_runner.sha256_file(model_path),
                      "bytes": os.path.getsize(model_path)},
            "lora": ({"path": os.path.expanduser(args.lora),
                      "name": os.path.basename(args.lora),
                      "sha256": suite_runner.sha256_file(
                          os.path.expanduser(args.lora))}
                     if args.lora else None),
            "budgets": suite_runner.BUDGETS,
            "seed_overlap_max_jaccard": round(worst, 3),
            "conditions": {},
        }
        out_path = os.path.join(
            args.out, "assist-ab-%s-%d.json" % (args.label, stamp))

    def save():
        with open(out_path, "w") as f:
            json.dump(result, f, indent=2, default=str)

    if not wait_window(args.window_wait_s, "server start"):
        raise SystemExit("box window never opened; not starting")
    suite_runner._raise_transport_timeouts()
    server = suite_runner.LocalServer(
        model_path, args.port, ctx=args.ctx, lora=args.lora,
        log_path=os.path.join(run_root, "llama-server.log"),
        extra_args=shlex.split(args.server_args))
    scorer = None
    if not args.skip_test20:
        sys.path.insert(0, TEST20_DIR)
        import scorer as scorer_mod
        scorer = scorer_mod
    try:
        # Server start can die under memory pressure (observed:
        # SIGILL/OOM during model load when another track
        # grabbed RAM mid-load). Retry through the window gate
        # instead of dying with the measurement unrun.
        start_attempts = 0
        while True:
            start_attempts += 1
            try:
                server.start()
                break
            except SystemExit as exc:
                print("server start attempt %d failed: %s"
                      % (start_attempts, exc), flush=True)
                if start_attempts >= 10:
                    raise
                if not wait_window(args.window_wait_s,
                                   "server restart"):
                    raise SystemExit(
                        "box window never reopened for server "
                        "restart")
        result["server"] = {"binary": server.binary,
                            "model_id": server.model_id,
                            "probe": server.probe_tool_call()}
        print("probe:", json.dumps(result["server"]["probe"]),
              flush=True)
        save()
        from hub.engineering import embeddings as emb
        from hub.engineering import policy as _policy
        from hub.engineering import router as _router
        from hub.engineering import runtime as _runtime
        from hub.engineering import store as _store
        profile_kwargs = {}
        if "role" in _router.ProviderProfile.__init__.__code__.co_varnames:
            profile_kwargs["role"] = "worker"
        profiles = [_router.ProviderProfile(
            "assist-ab-local", "http://127.0.0.1:%d/v1" % args.port,
            server.model_id, kind="local_llama", external=False,
            allow_private_data=True, priority=0,
            context_limit=args.ctx, **profile_kwargs)]
        cap_profile = _policy.CapabilityProfile(
            allow_escalation=False)
        for cond in conditions:
            assist_on = cond == "on"
            cond_root = os.path.join(run_root, cond)
            os.makedirs(cond_root, exist_ok=True)
            store = _store.Store(cond_root)
            router = _router.Router(profiles=profiles, store=store)
            runtime = _runtime.Runtime(
                store, data_dir=os.path.join(cond_root, "regula"),
                provider=router, profile=cap_profile)
            assist = emb.AssistEngine(store)
            ok, dims = embedding_preflight(
                assist, args.window_wait_s)
            print("condition %s embedding preflight: ok=%s "
                  "dims=%s" % (cond, ok, dims), flush=True)
            if not ok:
                raise SystemExit(
                    "embedding server never answered; refusing "
                    "to measure a crippled ON condition")
            prior = (result.get("conditions") or {}).get(cond) or {}
            if store.count_embeddings("procedure") > 0 and \
                    prior.get("seed_bank"):
                # Resumed condition: bank already seeded.
                seed_report = prior["seed_bank"]
                print("condition %s seed bank: reused (%s)"
                      % (cond, seed_report), flush=True)
            else:
                seed_report = seed_bank(store, assist, cond_root)
                seed_report["embedding_dims"] = dims
                seed_report["procedure_embeddings"] = \
                    store.count_embeddings("procedure")
                seed_report["failure_embeddings"] = \
                    store.count_embeddings("failure")
                print("condition %s seed bank: %s"
                      % (cond, seed_report), flush=True)
            if assist_on and (
                    seed_report["procedure_embeddings"] == 0
                    or seed_report["failure_embeddings"] == 0):
                raise SystemExit(
                    "seed bank produced no embeddings; ON "
                    "condition would measure nothing")
            cond_result = prior or {"seed_bank": seed_report,
                                    "suite": [], "test20": []}
            cond_result["seed_bank"] = seed_report
            result["conditions"][cond] = cond_result
            save()
            # Rows recorded before validity tracking existed
            # (interrupted fragments) get their validity
            # recomputed from the store; invalid rows are
            # dropped so the task reruns.
            for key in ("suite", "test20"):
                kept = []
                for row in cond_result.get(key) or []:
                    if "valid" not in row and row.get("job_id"):
                        job = store.get_job(row["job_id"]) or {}
                        events = store.list_events(
                            row["job_id"], limit=5000)
                        row["valid"] = not transport_invalid(
                            job, events)
                        row["provider_errors"] = sum(
                            1 for e in events
                            if e.get("kind") == "provider_error")
                    if row.get("valid") is False:
                        cond_result.setdefault(
                            "invalid_attempts", []).append(
                            {"eval": key, "id": row.get("id"),
                             "job_id": row.get("job_id"),
                             "provider_errors":
                                 row.get("provider_errors")})
                    else:
                        kept.append(row)
                cond_result[key] = kept
            # A task that keeps dying of transport failures
            # across runner processes would rerun forever
            # (each process resets its attempt budget). Cap
            # total invalid attempts per task: at the cap the
            # task is recorded as invalid-done and the A/B
            # reports it unpaired, instead of stalling the
            # whole measurement on one unlucky task.
            invalid_counts = {}
            for att in cond_result.get("invalid_attempts") or []:
                k = (att.get("eval"), att.get("id"))
                invalid_counts[k] = invalid_counts.get(k, 0) + 1
            for key in ("suite", "test20"):
                have = {r["id"] for r in cond_result.get(key)
                        or []}
                for (ev, tid), n in sorted(invalid_counts.items()):
                    if ev == key and n >= 6 and tid not in have:
                        cond_result[key].append({
                            "id": tid, "pass": False,
                            "valid": False,
                            "invalid_exhausted": True,
                            "invalid_attempts_total": n,
                            "wall_seconds": 0,
                            "detail": "transport-invalid on %d "
                                      "attempts; recorded "
                                      "unpaired" % n})
                        print("== [%s] %s %s invalid-exhausted "
                              "(%d attempts); recorded unpaired"
                              % (cond, key, tid, n), flush=True)
            suite_done = {r["id"] for r in cond_result.get("suite")
                          or []}
            test20_done = {r["id"] for r in cond_result.get("test20")
                           or []}
            if not args.skip_suite:
                for task in suite_selected:
                    if task["id"] in suite_done:
                        print("== [%s] suite %s (resumed: done)"
                              % (cond, task["id"]), flush=True)
                        continue
                    # Between tasks the LoRA ports gate, plus a
                    # low RAM floor: our own model server
                    # legitimately holds the RAM the start gate
                    # required, but if other work (QEMU guests)
                    # squeezes available RAM near zero the
                    # server risks an OOM kill mid-task — wait
                    # instead of feeding tasks into a dying box.
                    if not wait_window(args.window_wait_s,
                                       "suite %s %s"
                                       % (cond, task["id"]),
                                       min_ram_mb=1200):
                        raise SystemExit(
                            "box window closed mid-run; stopping")
                    print("== [%s] suite %s %s"
                          % (cond, task["id"], task["name"]),
                          flush=True)
                    r = None
                    for attempt in range(3):
                        if attempt:
                            if not wait_window(
                                    args.window_wait_s,
                                    "suite %s %s retry"
                                    % (cond, task["id"]),
                                    min_ram_mb=1200):
                                raise SystemExit(
                                    "box window closed "
                                    "mid-run; stopping")
                            ensure_server(server, result,
                                          force=True)
                        else:
                            ensure_server(server, result)
                        try:
                            r = run_suite_task(task, runtime, store,
                                               cond_root, assist_on)
                        except Exception as exc:
                            r = {"id": task["id"],
                                 "name": task["name"],
                                 "level": task["level"],
                                 "pass": False, "valid": False,
                                 "provider_errors": 0,
                                 "error": "runner: %s: %s"
                                 % (type(exc).__name__, exc),
                                 "tool_calls": 0,
                                 "failed_tool_calls": 0,
                                 "tool_parse_failures": 0,
                                 "loop_corrections": 0,
                                 "inference_calls": 0,
                                 "tokens_in": 0, "tokens_out": 0,
                                 "wall_seconds": 0.0,
                                 "verify_detail":
                                     "runner exception"}
                        if r.get("valid") is not False:
                            break
                        cond_result.setdefault(
                            "invalid_attempts", []).append(
                            {"eval": "suite", "id": task["id"],
                             "attempt": attempt + 1,
                             "job_id": r.get("job_id"),
                             "provider_errors":
                                 r.get("provider_errors"),
                             "error": r.get("error")})
                        save()
                        print("   INVALID attempt %d (transport); "
                              "restarting server and rerunning"
                              % (attempt + 1), flush=True)
                    r["attempts"] = attempt + 1
                    cond_result["suite"].append(r)
                    cond_result["suite_summary"] = summarize(
                        cond_result["suite"])
                    save()
                    print("   %s tools=%s calls=%s wall=%.0fs"
                          % ("PASS" if r["pass"] else "FAIL",
                             r.get("tool_sequence"),
                             r.get("inference_calls"),
                             r.get("wall_seconds") or 0), flush=True)
            if not args.skip_test20:
                for task in test20_selected:
                    if task["id"] in test20_done:
                        print("== [%s] test20 %s (resumed: done)"
                              % (cond, task["id"]), flush=True)
                        continue
                    if not wait_window(args.window_wait_s,
                                       "test20 %s %s"
                                       % (cond, task["id"]),
                                       min_ram_mb=1200):
                        raise SystemExit(
                            "box window closed mid-run; stopping")
                    print("== [%s] test20 %s %s"
                          % (cond, task["id"],
                             task.get("category")), flush=True)
                    r = None
                    for attempt in range(3):
                        if attempt:
                            if not wait_window(
                                    args.window_wait_s,
                                    "test20 %s %s retry"
                                    % (cond, task["id"]),
                                    min_ram_mb=1200):
                                raise SystemExit(
                                    "box window closed "
                                    "mid-run; stopping")
                            ensure_server(server, result,
                                          force=True)
                        else:
                            ensure_server(server, result)
                        try:
                            r = run_test20_task(task, runtime, store,
                                                cond_root, assist_on,
                                                scorer)
                        except Exception as exc:
                            r = {"id": task["id"], "pass": False,
                                 "valid": False,
                                 "provider_errors": 0,
                                 "error": "runner: %s: %s"
                                 % (type(exc).__name__, exc),
                                 "tool_calls": 0,
                                 "failed_tool_calls": 0,
                                 "tool_parse_failures": 0,
                                 "loop_corrections": 0,
                                 "inference_calls": 0,
                                 "tokens_in": 0, "tokens_out": 0,
                                 "wall_seconds": 0.0}
                        if r.get("valid") is not False:
                            break
                        cond_result.setdefault(
                            "invalid_attempts", []).append(
                            {"eval": "test20", "id": task["id"],
                             "attempt": attempt + 1,
                             "job_id": r.get("job_id"),
                             "provider_errors":
                                 r.get("provider_errors"),
                             "error": r.get("error")})
                        save()
                        print("   INVALID attempt %d (transport); "
                              "restarting server and rerunning"
                              % (attempt + 1), flush=True)
                    r["attempts"] = attempt + 1
                    cond_result["test20"].append(r)
                    cond_result["test20_summary"] = summarize(
                        cond_result["test20"])
                    save()
                    print("   %s tool_only=%s tools=%s wall=%.0fs"
                          % ("PASS" if r["pass"] else "FAIL",
                             r.get("tool_only_pass"),
                             r.get("tool_sequence"),
                             r.get("wall_seconds") or 0), flush=True)
            store.close()
    finally:
        try:
            server.stop()
        except Exception:
            pass
    result["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                          time.gmtime())
    save()
    # Markdown summary alongside the JSON.
    md_lines = ["## Assist A/B — %s (%s)"
                % (args.label, result["started_at"]), "",
                "Model: `%s`%s. Seed-bank max overlap Jaccard %s."
                % (result["model"]["name"],
                   " + LoRA `%s`" % result["lora"]["name"]
                   if result["lora"] else "",
                   result["seed_overlap_max_jaccard"]), ""]
    off = result["conditions"].get("off") or {}
    on = result["conditions"].get("on") or {}
    if off.get("suite") and on.get("suite"):
        md_lines.append(md_table(
            off["suite"], on["suite"],
            off["suite_summary"], on["suite_summary"],
            "Tool-usage suite (runtime, shared store)"))
    if off.get("test20") and on.get("test20"):
        md_lines.append(md_table(
            off["test20"], on["test20"],
            off["test20_summary"], on["test20_summary"],
            "test20 (runtime-driven variant, LoRA scorer)"))
    md_path = os.path.join(args.out, "ASSIST-AB.md")
    with open(md_path, "a") as f:
        f.write("\n".join(md_lines) + "\n")
    print("wrote %s and %s" % (out_path, md_path), flush=True)


if __name__ == "__main__":
    main()
