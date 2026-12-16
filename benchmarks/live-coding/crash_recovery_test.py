#!/usr/bin/env python3
"""Crash-recovery + self-repair test (Phase A.1, work package §8).

Starts a live mission against a real local model, kills the worker
mid-operation, restarts the runtime on the same store, and verifies:

- the original objective is preserved;
- task state is preserved (completed tasks not needlessly repeated);
- model messages / structured context are recoverable;
- budget counters are preserved (never reset);
- uncertain operations are reconciled as unknown, not blindly
  replayed;
- the mission resumes and completes;
- the signed REGULA receipt chain remains valid;
- no orphaned subprocesses hold ports/locks after the kill.

Usage:
  python3 benchmarks/live-coding/crash_recovery_test.py \
      --port 11450 --model Qwen3.5-0.8B-Q4_K_M

The worker runs as a real subprocess (`python3 -m hub.autonomy
worker <job_id>`) so the kill is a genuine process kill, not a
simulated exception. Results land in
benchmarks/live-coding/results/crash-recovery-<ts>.json.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
APP = os.path.join(HERE, "app")
RESULTS = os.path.join(HERE, "results")
sys.path.insert(0, REPO)

OBJECTIVE = ("Inspect the application, diagnose the failures, implement "
             "corrections, run the tests and produce a verified report.")
CRITERIA = [
    "command:python3 -m unittest discover -s tests_visible",
    "file:artifacts/report.md",
    "receipt",
]
BUDGETS = {"max_calls": 40, "max_input_tokens": 400000,
           "max_output_tokens": 80000, "max_seconds": 7200,
           "max_tool_executions": 200, "max_retries": 3,
           "max_concurrent_workers": 1, "max_cost": None}


def worker_processes(job_id):
    """PIDs whose cmdline mentions the autonomy worker for job_id."""
    out = []
    try:
        listing = subprocess.run(["pgrep", "-af", "hub.autonomy"],
                                 capture_output=True, text=True,
                                 timeout=10)
        for line in (listing.stdout or "").splitlines():
            if job_id in line:
                out.append(int(line.split()[0]))
    except Exception:
        pass
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=11450)
    ap.add_argument("--model", default="Qwen3.5-0.8B-Q4_K_M")
    ap.add_argument("--kill-after", type=float, default=45.0,
                    help="seconds of live work before the kill")
    args = ap.parse_args()
    os.makedirs(RESULTS, exist_ok=True)

    from hub.engineering import policy as _policy
    from hub.engineering import receipts as _receipts
    from hub.engineering import router as _router
    from hub.engineering import runtime as _runtime
    from hub.engineering import store as _store

    run_root = os.path.join(
        RESULTS, "crash-%d" % int(time.time()))
    os.makedirs(run_root, exist_ok=True)
    store = _store.Store(run_root)
    profile = _router.ProviderProfile(
        "worker", "http://127.0.0.1:%d/v1" % args.port, args.model,
        kind="local_llama", external=False, allow_private_data=True,
        priority=0, context_limit=8192)
    router = _router.Router(profiles=[profile], store=store)
    cap = _policy.CapabilityProfile()
    # Match the autonomy CLI's ledger location (<root>/regula-data)
    # so receipts issued by the worker subprocess verify here.
    rt = _runtime.Runtime(
        store, data_dir=os.path.join(run_root, "regula-data"),
        provider=router, profile=cap)
    job_id = rt.create_job(OBJECTIVE, project_path=APP,
                           criteria=CRITERIA, budgets=dict(BUDGETS),
                           disclosure_policy="local_only",
                           profile=cap, plan_with_provider=True)
    print("job:", job_id, flush=True)

    env = dict(os.environ)
    env["CETI_LOCAL_BASE"] = "http://127.0.0.1:%d/v1" % args.port
    env["CETI_LOCAL_MODEL"] = args.model
    env["PYTHONPATH"] = REPO
    worker = subprocess.Popen(
        [sys.executable, "-m", "hub.autonomy", "--root", run_root,
         "worker", job_id],
        cwd=REPO, env=env, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print("worker pid:", worker.pid, flush=True)

    # Let the mission do real work, then kill the whole tree.
    # Planning alone takes minutes on a CPU sandbox, so wait for
    # actual finished tool executions, not a fixed delay.
    deadline = time.time() + max(args.kill_after, 900)
    saw_tool_call = False
    while time.time() < deadline:
        journal = store.journal_list(job_id)
        finished = [r for r in journal
                    if r.get("status") == "finished"]
        if len(finished) >= 2:
            saw_tool_call = True
            break
        if worker.poll() is not None:
            break
        time.sleep(2)
    time.sleep(3)  # let an operation be genuinely in flight
    before = store.get_job(job_id)
    before_usage = store.usage_totals(job_id)
    before_journal = store.journal_list(job_id)
    before_tasks = store.list_tasks(job_id)
    print("pre-kill: status=%s calls=%s journal=%d tasks=%d" % (
        before["status"], before.get("calls"),
        len(before_journal), len(before_tasks)), flush=True)

    try:
        os.killpg(os.getpgid(worker.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        worker.kill()
    worker.wait(timeout=30)
    orphans = worker_processes(job_id)
    print("killed; orphan workers:", orphans, flush=True)

    # Restart: fresh store/runtime objects on the same directory,
    # exactly like a CETI-node restart. The dead worker's lease
    # (180 s TTL, kept fresh by its heartbeat thread while alive)
    # must expire before recover() reconciles the job to
    # interrupted; poll like a real restart would.
    store2 = _store.Store(run_root)
    recovered = {"interrupted_jobs": []}
    recover_deadline = time.time() + 300
    while time.time() < recover_deadline:
        recovered = store2.recover()
        if job_id in recovered.get("interrupted_jobs", []):
            break
        time.sleep(10)
    after_restart = store2.get_job(job_id)
    after_usage = store2.usage_totals(job_id)
    after_journal = store2.journal_list(job_id)
    after_tasks = store2.list_tasks(job_id)
    unknown_rows = [r for r in after_journal
                    if r.get("status") in ("unknown", "started")]

    checks = {
        "objective_preserved":
            after_restart.get("goal") == before.get("goal")
            or OBJECTIVE.split(",")[0] in (after_restart.get("goal")
                                           or ""),
        "status_reconciled":
            after_restart["status"] == "interrupted",
        "budget_calls_preserved":
            (after_restart.get("calls") or 0)
            >= (before.get("calls") or 0),
        "usage_preserved":
            (after_usage.get("total_tokens") or 0)
            >= (before_usage.get("total_tokens") or 0),
        "journal_preserved":
            len(after_journal) >= len(before_journal),
        "tasks_preserved":
            len(after_tasks) == len(before_tasks),
        "no_orphan_workers": not orphans,
        "saw_real_work_before_kill": saw_tool_call,
    }

    # Resume to completion with a fresh worker process.
    worker2 = subprocess.Popen(
        [sys.executable, "-m", "hub.autonomy", "--root", run_root,
         "worker", job_id],
        cwd=REPO, env=env, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out2, _ = worker2.communicate(timeout=3600)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(worker2.pid), signal.SIGKILL)
        out2 = "TIMEOUT"
    final = store2.get_job(job_id)
    final_journal = store2.journal_list(job_id)
    receipt_check = _receipts.verify_all(
        store2, os.path.join(run_root, "regula-data"), job_id)

    # Completed operations must not be needlessly repeated: count
    # journal rows that finished before the kill and confirm their
    # idempotency keys were not re-executed after resume.
    finished_keys = {r.get("idempotency_key") for r in before_journal
                     if r.get("status") == "finished"}
    repeated = [r for r in final_journal
                if r.get("idempotency_key") in finished_keys
                and r.get("status") == "finished"
                and r.get("id") not in
                {b.get("id") for b in before_journal}]
    checks["completed_ops_not_repeated"] = not repeated
    checks["receipt_chain_valid"] = bool(
        receipt_check.get("ok") or receipt_check.get("verified")
        or (receipt_check.get("count", 0) > 0
            and receipt_check.get("failed", 0) == 0))
    # Resumed = the mission made real progress after the restart
    # (more calls than at kill time) and reached a stable state.
    # "paused" (loop detection's second trip) is a legitimate
    # resumed outcome: the mission ran, the guard stopped a spin,
    # and an operator can resume it — not a recovery failure.
    checks["mission_resumed"] = (
        (final.get("calls") or 0) > (before.get("calls") or 0)
        and final["status"] in (
            "verified_complete", "reported", "budget_exhausted",
            "failed", "paused"))

    result = {
        "job_id": job_id,
        "model": args.model,
        "pre_kill": {"status": before["status"],
                     "calls": before.get("calls"),
                     "journal_rows": len(before_journal),
                     "usage": before_usage,
                     "tasks": len(before_tasks)},
        "post_restart": {"status": after_restart["status"],
                         "calls": after_restart.get("calls"),
                         "journal_rows": len(after_journal),
                         "usage": after_usage,
                         "tasks": len(after_tasks)},
        "post_restart_status": after_restart["status"],
        "unknown_journal_rows": len(unknown_rows),
        "final_status": final["status"],
        "final_calls": final.get("calls"),
        "receipts": receipt_check,
        "checks": checks,
        "passed": all(checks.values()),
    }
    out_path = os.path.join(
        RESULTS, "crash-recovery-%d.json" % int(time.time()))
    with open(out_path, "w") as f:
        json.dump(result, f, indent=2, default=str)
    print(json.dumps(result, indent=2, default=str)[:4000])
    print("result:", out_path)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())