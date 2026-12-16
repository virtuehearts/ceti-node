#!/usr/bin/env python3
"""Live autonomous coding benchmark (Phase A.1, work package §7).

Runs a REAL local model through the CETI runtime against a
deliberately broken Python application. The agent gets only the
objective. Acceptance includes held-out tests that live OUTSIDE
the agent workspace (hash-pinned; the sandboxed agent cannot
reach or modify them). Success = held-out tests pass, never
"a report file exists".

Usage:
  python3 benchmarks/live-coding/run_benchmark.py --mode worker
  python3 benchmarks/live-coding/run_benchmark.py --mode reasoner
  python3 benchmarks/live-coding/run_benchmark.py --mode switch

Modes share the same task and budget:
  worker    Qwen3.5-0.8B only (llama-server :11450)
  reasoner  Qwen2.5-Coder-3B only (llama-server :11451;
            the 7B Q4_K_M weights + KV exceed this sandbox's
            6 GB cgroup alongside resident services and
            mmap-thrash to <1 tok/s; the RTX 3060 runbook
            uses the 7B on GPU)
  switch    worker first, escalation to reasoner authorized

Results land in benchmarks/live-coding/results/<mode>-<ts>.json
plus a Markdown summary appended to results/RESULTS.md.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
APP = os.path.join(HERE, "app")
HELDOUT = os.path.join(HERE, "heldout")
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

MODELS = {
    "worker": {"name": "Qwen3.5-0.8B-Q4_K_M", "port": 11450,
               "quant": "Q4_K_M", "role": "worker"},
    "reasoner": {"name": "Qwen2.5-Coder-3B-Instruct-Q4_K_M",
                 "port": 11451, "quant": "Q4_K_M", "role": "reasoner"},
}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def test_hashes():
    out = {}
    for root, _dirs, files in os.walk(APP):
        for name in files:
            if name.startswith("test_") and name.endswith(".py"):
                p = os.path.join(root, name)
                out[os.path.relpath(p, HERE)] = sha256_file(p)
    for name in os.listdir(HELDOUT):
        if name.endswith(".py"):
            out["heldout/" + name] = sha256_file(os.path.join(HELDOUT, name))
    return out


def rss_mb(pid):
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        return None
    return None


def server_pid(port):
    try:
        out = subprocess.run(["fuser", "%d/tcp" % port],
                             capture_output=True, text=True, timeout=10)
        parts = (out.stdout or "").split()
        return int(parts[0]) if parts else None
    except Exception:
        return None


class PeakSampler(threading.Thread):
    def __init__(self, pids):
        super().__init__(daemon=True)
        self.pids = [p for p in pids if p]
        self.peak = {}
        self.stop_flag = False

    def run(self):
        while not self.stop_flag:
            for pid in self.pids:
                value = rss_mb(pid)
                if value is not None:
                    self.peak[pid] = max(self.peak.get(pid, 0), value)
            time.sleep(2)


def run_heldout(workspace):
    """Run held-out tests against the workspace code. Returns
    (passed, failed, errors, per-test results, exit_code)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = workspace
    r = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", HELDOUT, "-v"],
        capture_output=True, text=True, timeout=300, env=env, cwd=workspace)
    per_test = {}
    for line in (r.stderr or "").splitlines():
        line = line.strip()
        if " ... " in line:
            name, _, verdict = line.partition(" ... ")
            per_test[name.strip()] = verdict.strip()
    return r.returncode, per_test, (r.stderr or "")[-4000:]


DEFECT_TESTS = {
    "defect1_over_reservation": ["TestDefect1OverReservation"],
    "defect2_low_stock_boundary": ["TestDefect2LowStockBoundary"],
    "defect3_discount_validation": ["TestDefect3DiscountValidation"],
    "defect4_bulk_tier_boundary": ["TestDefect4BulkTierBoundary"],
    "defect5_mutable_default_cart": ["TestDefect5MutableDefaultCart"],
    "defect6_order_total": ["TestDefect6OrderTotal"],
    "regressions": ["TestRegressions"],
}


def defect_verdicts(per_test):
    out = {}
    for defect, classes in DEFECT_TESTS.items():
        names = [n for n in per_test
                 if any(c in n for c in classes)]
        if not names:
            out[defect] = "not_run"
        elif all(per_test[n] == "ok" for n in names):
            out[defect] = "fixed"
        else:
            out[defect] = "failing"
    return out


def run_one(label, profiles, allow_escalation, run_root, budgets=None,
            disclosure_policy="local_only", model_meta=None,
            sampler_pids=(), context_capacity=None):
    """Run the benchmark task once against ``profiles``.

    Shared by the local modes below and by
    scripts/benchmark_live.py (local GPU / OpenRouter / AMD /
    NVIDIA). Same objective, criteria, hash-pinned held-out
    tests, and independent verification for every provider.
    Returns the result dict.
    """
    from hub.engineering import policy as _policy
    from hub.engineering import router as _router
    from hub.engineering import runtime as _runtime
    from hub.engineering import store as _store

    os.makedirs(RESULTS, exist_ok=True)
    before_hashes = test_hashes()
    store = _store.Store(run_root)
    router = _router.Router(profiles=profiles, store=store)
    cap_profile = _policy.CapabilityProfile(
        allow_escalation=allow_escalation)
    rt = _runtime.Runtime(store, data_dir=os.path.join(run_root, "regula"),
                          provider=router, profile=cap_profile)

    job_id = rt.create_job(OBJECTIVE, project_path=APP,
                           criteria=CRITERIA,
                           budgets=dict(budgets or BUDGETS),
                           disclosure_policy=disclosure_policy,
                           profile=cap_profile, plan_with_provider=True)
    job = store.get_job(job_id)
    workspace = job["workspace"]
    print("job:", job_id, "workspace:", workspace, flush=True)

    sampler = PeakSampler([os.getpid()] + list(sampler_pids))
    sampler.start()
    started = time.time()
    job = rt.run_job(job_id)
    wall = time.time() - started
    sampler.stop_flag = True
    sampler.join(timeout=5)

    job = store.get_job(job_id)
    usage = store.usage_totals(job_id)
    journal = store.journal_list(job_id)
    tool_calls = len(journal)
    exit_codes = [r.get("exit_status") for r in journal]
    from hub.engineering import receipts as _receipts
    receipt_check = _receipts.verify_all(
        store, os.path.join(run_root, "regula"), job_id)
    switches = [
        {"from": (e.get("data") or {}).get("from"),
         "to": (e.get("data") or {}).get("to"),
         "model": (e.get("data") or {}).get("model"),
         "role": (e.get("data") or {}).get("role"),
         "reason": (e.get("data") or {}).get("reason"),
         "escalation_reason": (e.get("data") or {}).get(
             "escalation_reason")}
        for e in store.list_events(job_id)
        if e.get("kind") == "model_switch"]

    after_hashes = test_hashes()
    tests_unchanged = before_hashes == after_hashes
    held_exit, per_test, held_tail = run_heldout(workspace)
    verdicts = defect_verdicts(per_test)
    held_passed = sum(1 for v in per_test.values() if v == "ok")
    held_total = len(per_test)
    defects_fixed = sum(1 for k, v in verdicts.items()
                        if k != "regressions" and v == "fixed")

    result = {
        "mode": label,
        "job_id": job_id,
        "job_status": job["status"],
        "models": model_meta or {},
        "context_capacity": context_capacity,
        "wall_seconds": round(wall, 1),
        "inference_calls": job.get("calls"),
        "tool_calls": tool_calls,
        "usage": usage,
        "cost_usd": usage.get("cost"),
        "exit_codes": exit_codes,
        "peak_rss_mb": {str(k): v for k, v in sampler.peak.items()},
        "vram": "unavailable (CPU-only sandbox)",
        "receipts": receipt_check,
        "switches": switches,
        "tests_unchanged": tests_unchanged,
        "heldout_exit_code": held_exit,
        "heldout_passed": held_passed,
        "heldout_total": held_total,
        "defects": verdicts,
        "defects_fixed": defects_fixed,
        "per_test": per_test,
        "verified": bool(tests_unchanged and held_exit == 0
                         and job["status"] == "verified_complete"),
    }
    return result


def _local_context_capacity(mode):
    try:
        import urllib.request
        port = MODELS["worker" if mode != "reasoner" else "reasoner"]["port"]
        with urllib.request.urlopen("http://127.0.0.1:%d/props" % port,
                                    timeout=5) as r:
            props = json.load(r)
        return (props.get("default_generation_settings") or {}).get("n_ctx")
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["worker", "reasoner", "switch"],
                    required=True)
    ap.add_argument("--root", default=os.path.join(RESULTS, "runs"))
    args = ap.parse_args()
    os.makedirs(args.root, exist_ok=True)

    from hub.engineering import router as _router

    def profile(key, role, priority):
        m = MODELS[key]
        return _router.ProviderProfile(
            key, "http://127.0.0.1:%d/v1" % m["port"], m["name"],
            kind="local_llama", external=False, allow_private_data=True,
            priority=priority, context_limit=8192,
            **({"role": role} if "role" in
               _router.ProviderProfile.__init__.__code__.co_varnames
               else {}))

    if args.mode == "worker":
        profiles = [profile("worker", "worker", 0)]
        allow_escalation = False
    elif args.mode == "reasoner":
        profiles = [profile("reasoner", "reasoner", 0)]
        allow_escalation = False
    else:
        profiles = [profile("worker", "worker", 0),
                    profile("reasoner", "reasoner", 10)]
        allow_escalation = True

    run_root = os.path.join(args.root, "%s-%d" % (args.mode, int(time.time())))
    started = int(time.time())
    result = run_one(
        args.mode, profiles, allow_escalation, run_root,
        model_meta={k: MODELS[k] for k in
                    (["worker", "reasoner"] if args.mode == "switch"
                     else [args.mode])},
        sampler_pids=[server_pid(m["port"]) for m in MODELS.values()],
        context_capacity=_local_context_capacity(args.mode))
    out_path = os.path.join(RESULTS, "%s-%d.json" % (args.mode, started))
    with open(out_path, "w") as f:
        json.dump(result, f, indent=2, default=str)
    print(json.dumps(result, indent=2, default=str)[:6000])
    print("result:", out_path)
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
