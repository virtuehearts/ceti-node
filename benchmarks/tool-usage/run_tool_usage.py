#!/usr/bin/env python3
"""Tool-usage test suite for small local models.

Graduated single-purpose tasks (benchmarks/tool-usage/tasks.py)
run through the real CETI runtime against a local llama-server.
Pass/fail is decided by independent deterministic checks over
the finished workspace (plus hash-pinned held-out tests where a
task has them), never by model prose. The suite separates
harness defects from model limits: per task it records the tool
sequence, failed/malformed tool calls, loop corrections,
tokens, and time.

Usage:
  python3 benchmarks/tool-usage/run_tool_usage.py \
      --model ~/workspace/models/gguf/Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf \
      --label qwen25-coder-3b

  # With a LoRA adapter (e.g. a tool-calling LoRA GGUF):
  python3 benchmarks/tool-usage/run_tool_usage.py \
      --model <base.gguf> --lora <adapter.gguf> --label 3b+lora

  # Subset of tasks:
  ... --tasks t01,t02,t08

The runner starts its own llama-server on --port (default
11460), probes tool calling once, runs the tasks, stops the
server, and writes results/<label>-<ts>.json plus a summary
section in results/RESULTS.md. Results are written after every
task, so an interrupted run keeps its evidence.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
RESULTS = os.path.join(HERE, "results")
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import tasks as suite_tasks  # noqa: E402

BUDGETS = {"max_calls": 12, "max_input_tokens": 150000,
           "max_output_tokens": 24000, "max_seconds": 5400,
           "max_tool_executions": 40, "max_retries": 2,
           "max_concurrent_workers": 1, "max_cost": None}

# Suite-local transport timeout. The product default (180 s
# to first token / per streaming read) suits GPU/cloud
# latency; on a contended CPU sandbox, first-token latency
# for a multi-thousand-token worker prompt can exceed it
# (measured: 3,319-token prompt at ~5 tok/s under memory
# thrash). The suite measures tool-usage capability, not
# sandbox latency, so suite runs raise the transport timeout
# and the per-task wall budget; call/token budgets (the
# capability-relevant limits) are unchanged. Product code
# and defaults are untouched.
TRANSPORT_TIMEOUT_S = 1800


def _raise_transport_timeouts(seconds=TRANSPORT_TIMEOUT_S):
    from hub.engineering import router as _router
    orig = _router.http_transport
    orig_stream = _router.http_transport_stream
    _router.http_transport = (
        lambda p, pl, timeout=seconds: orig(p, pl, timeout=timeout))
    _router.http_transport_stream = (
        lambda p, pl, timeout=seconds: orig_stream(
            p, pl, timeout=timeout))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# ---------------------------------------------------------------- server

class LocalServer:
    def __init__(self, model_path, port, ctx=8192, lora=None,
                 log_path=None, extra_args=None):
        self.model_path = os.path.abspath(model_path)
        self.port = port
        self.extra_args = list(extra_args or [])
        self.ctx = ctx
        self.lora = os.path.abspath(lora) if lora else None
        self.log_path = log_path
        self.proc = None
        self.model_id = None
        self.binary = None
        self.lora_adapters = None

    def _listener_pid(self):
        try:
            out = subprocess.run(["fuser", "%d/tcp" % self.port],
                                 capture_output=True, text=True,
                                 timeout=10)
            parts = (out.stdout or "").split()
            return int(parts[0]) if parts else None
        except Exception:
            return None

    def _cmdline(self, pid):
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                return f.read().decode(errors="replace")
        except OSError:
            return ""

    def start(self):
        from hub.llama import find_server, server_args
        if self._listener_pid():
            raise SystemExit(
                "port %d already has a listener; free it first"
                % self.port)
        # Chat/tool-calling harness only: the EmbeddingGemma
        # build gate (find_server's default min_build) does not
        # apply here, and an explicit LLAMA_BIN operator
        # override must win. (On the 2026-12-13 post-reboot VM
        # incarnation the default b11941 binary SIGILLs during
        # model load while the box's llama-safe build loads
        # fine; LLAMA_BIN selects it. The chosen binary is
        # recorded in the results JSON.)
        server = find_server(min_build=None)
        if not server:
            raise SystemExit("no llama-server found (find_server)")
        self.binary = server
        cmd = server_args(server) + [
            "-m", self.model_path, "-c", str(self.ctx),
            "--host", "127.0.0.1", "--port", str(self.port),
            "--n-gpu-layers", "0", "--jinja",
            "--reasoning-budget", "512",
            "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
            # Pin threads to the sandbox CPU budget: llama's
            # default thread count oversubscribes a 1.5-CPU
            # cgroup and prompt processing collapses under
            # contention (measured ~0.15 tok/s unpinned).
            "--threads", "2", "--threads-batch", "2",
            "--parallel", "1",
            # Larger micro-batch: prompt processing is the
            # latency driver on CPU; 1024-token ubatches raise
            # prompt throughput vs the 512 default.
            "--batch-size", "2048", "--ubatch-size", "1024"]
        if self.lora:
            cmd += ["--lora", self.lora]
        # Operator-supplied llama-server args (e.g. a
        # --chat-template-file for models whose embedded
        # template cannot do tool calls). Recorded in results.
        cmd += self.extra_args
        print("starting:", " ".join(cmd), flush=True)
        log = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
        self.proc = subprocess.Popen(
            cmd, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True)
        deadline = time.time() + 300
        while time.time() < deadline:
            try:
                props = http_json(
                    "http://127.0.0.1:%d/props" % self.port, timeout=5)
                if props:
                    break
            except Exception:
                if self.proc.poll() is not None and not self._listener_pid():
                    raise SystemExit(
                        "llama-server exited early (code %s); see %s"
                        % (self.proc.returncode, self.log_path))
                time.sleep(2)
        else:
            raise SystemExit("llama-server did not become ready")
        # Verify by the listening process's cmdline, not the
        # launcher pid (llama-app forks its server child).
        self.listener_pid = self._listener_pid()
        cmdline = self._cmdline(self.listener_pid) if self.listener_pid else ""
        if os.path.basename(self.model_path) not in cmdline:
            raise SystemExit(
                "listener cmdline does not name the model: %r"
                % cmdline[:200])
        if self.lora and os.path.basename(self.lora) not in cmdline:
            raise SystemExit(
                "listener cmdline does not name the LoRA adapter: %r"
                % cmdline[:200])
        self.lora_adapters = None
        if self.lora:
            try:
                self.lora_adapters = http_json(
                    "http://127.0.0.1:%d/lora-adapters" % self.port)
            except Exception as exc:
                raise SystemExit(
                    "LoRA adapters not verifiable: %s" % exc)
            if not self.lora_adapters:
                raise SystemExit("server reports no LoRA adapters")
        models = http_json("http://127.0.0.1:%d/v1/models" % self.port)
        data = models.get("data") or []
        self.model_id = data[0]["id"] if data else os.path.basename(
            self.model_path)
        print("server ready: model_id=%s listener_pid=%d"
              % (self.model_id, self.listener_pid), flush=True)
        return self

    def probe_tool_call(self):
        """One completion with a dummy tool; report how the model
        expresses the call (structured / content-parsed / none).
        A tiny warm-up completion runs first so CPU prompt
        processing does not eat the probe's timeout."""
        from hub.engineering import router as _router
        try:
            http_json(
                "http://127.0.0.1:%d/v1/chat/completions" % self.port,
                {"model": self.model_id,
                 "messages": [{"role": "user", "content": "Say OK."}],
                 "max_tokens": 4, "temperature": 0.0}, timeout=600)
        except Exception:
            pass  # warm-up is best-effort; the probe reports reality
        payload = {
            "model": self.model_id,
            "messages": [
                {"role": "system",
                 "content": "You are a helpful assistant with tools."},
                {"role": "user",
                 "content": "What is the weather in Toronto? "
                            "Use the get_weather tool."}],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get the weather for a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"]}}}],
            "tool_choice": "auto",
            "max_tokens": 128, "temperature": 0.2,
        }
        started = time.time()
        try:
            resp = http_json(
                "http://127.0.0.1:%d/v1/chat/completions" % self.port,
                payload, timeout=600)
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:300]}
        elapsed = time.time() - started
        msg = ((resp.get("choices") or [{}])[0].get("message") or {})
        structured = msg.get("tool_calls") or []
        content = msg.get("content") or ""
        try:
            parsed, _cleaned, failures = \
                _router.parse_content_tool_calls(
                    content, {"get_weather"})
        except Exception as exc:  # the probe must never kill a run
            parsed, failures = [], -1
            content = (content + " [probe parse error: %s]" % exc)[:300]
        usage = resp.get("usage") or {}
        return {
            "ok": True,
            "structured_tool_calls": len(structured),
            "content_parsed_calls": len(parsed),
            "content_parse_failures": failures,
            "content_sample": content[:300],
            "elapsed_seconds": round(elapsed, 1),
            "tokens_in": usage.get("prompt_tokens"),
            "tokens_out": usage.get("completion_tokens"),
        }

    def stop(self):
        pid = getattr(self, "listener_pid", None) or self._listener_pid()
        if pid and os.path.basename(self.model_path) in self._cmdline(pid):
            try:
                os.kill(pid, 15)
            except OSError:
                pass
            deadline = time.time() + 20
            while time.time() < deadline and self._listener_pid():
                time.sleep(1)
            if self._listener_pid():
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
        if self.proc:
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
        print("server stopped (listener pid %s)" % pid, flush=True)


# ---------------------------------------------------------------- tasks

def _hash_tree(root, rels):
    out = {}
    for rel in rels:
        p = os.path.join(root, rel)
        out[rel] = sha256_file(p) if os.path.exists(p) else None
    return out


def _run_heldout(heldout_dir, workspace):
    # Judge the source on disk: a same-size edit inside one
    # mtime second can leave a .pyc Python treats as valid.
    suite_tasks.purge_pycache(workspace)
    env = dict(os.environ)
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    r = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s",
         heldout_dir, "-v"],
        capture_output=True, text=True, timeout=300,
        env=env, cwd=workspace)
    per_test = {}
    for line in (r.stderr or "").splitlines():
        line = line.strip()
        if " ... " in line:
            name, _, verdict = line.partition(" ... ")
            per_test[name.strip()] = verdict.strip()
    passed = sum(1 for v in per_test.values() if v == "ok")
    return {"exit_code": r.returncode, "passed": passed,
            "total": len(per_test), "per_test": per_test}


def _key_tools_present(key_tools, sequence):
    present = set(sequence)
    for item in key_tools:
        if isinstance(item, list):
            if not any(t in present for t in item):
                return False
        elif item not in present:
            return False
    return True


def run_task(task, profiles, run_root):
    from hub.engineering import policy as _policy
    from hub.engineering import receipts as _receipts
    from hub.engineering import router as _router
    from hub.engineering import runtime as _runtime
    from hub.engineering import store as _store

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
        heldout_hashes = _hash_tree(
            heldout_dir, sorted(task["heldout"]))

    store = _store.Store(task_root)
    router = _router.Router(profiles=profiles, store=store)
    cap_profile = _policy.CapabilityProfile(allow_escalation=False)
    rt = _runtime.Runtime(
        store, data_dir=os.path.join(task_root, "regula"),
        provider=router, profile=cap_profile)
    job_id = rt.create_job(
        task["objective"], project_path=project,
        criteria=list(task["criteria"]), budgets=dict(BUDGETS),
        disclosure_policy="local_only", profile=cap_profile,
        plan_with_provider=True)
    job = store.get_job(job_id)
    workspace = job["workspace"]
    if task.get("post_setup"):
        task["post_setup"](workspace)
    protected = task.get("protected") or []
    protected_before = _hash_tree(workspace, protected)

    started = time.time()
    error = None
    try:
        job = rt.run_job(job_id)
    except Exception as exc:  # one task must not kill the suite
        error = "%s: %s" % (type(exc).__name__, exc)
    wall = time.time() - started

    job = store.get_job(job_id) or {}
    usage = store.usage_totals(job_id)
    journal = store.journal_list(job_id)
    events = store.list_events(job_id, limit=2000)
    sequence = [r.get("tool") for r in journal]
    failed = [r for r in journal
              if r.get("exit_status") == "error"
              or r.get("status") != "finished"]
    parse_failures = sum(
        int((e.get("data") or {}).get("tool_parse_failures") or 0)
        for e in events if e.get("kind") == "tool_parse_failed")
    loops = sum(1 for e in events if e.get("kind") == "loop_correction")
    receipt_check = _receipts.verify_all(
        store, os.path.join(task_root, "regula"), job_id)

    protected_after = _hash_tree(workspace, protected)
    heldout_after = (_hash_tree(heldout_dir, sorted(task["heldout"]))
                     if heldout_dir else {})
    tests_unchanged = (protected_before == protected_after
                       and heldout_hashes == heldout_after)

    passed, detail = task["verify"](workspace)
    heldout = None
    if heldout_dir:
        heldout = _run_heldout(heldout_dir, workspace)
        if heldout["exit_code"] != 0:
            passed = False
            detail += " | heldout failed %s/%s" % (
                heldout["passed"], heldout["total"])
    if not tests_unchanged:
        passed = False
        detail += " | protected/heldout files changed"

    first_tool = sequence[0] if sequence else None
    row = {
        "id": task["id"], "name": task["name"], "level": task["level"],
        "pass": bool(passed),
        "job_id": job_id,
        "job_status": job.get("status"),
        "exhausted_dimension": job.get("exhausted_dimension") or None,
        "provider_errors": sum(
            1 for e in events if e.get("kind") == "provider_error"),
        "error": error,
        "tool_sequence": sequence,
        "tool_calls": len(journal),
        "failed_tool_calls": len(failed),
        "failed_tools": [r.get("tool") for r in failed],
        "tool_parse_failures": parse_failures,
        "loop_corrections": loops,
        "first_tool": first_tool,
        "first_tool_correct": first_tool in task["first_tools"],
        "key_tools_present": _key_tools_present(
            task["key_tools"], sequence),
        "inference_calls": job.get("calls"),
        "tokens_in": usage.get("prompt_tokens"),
        "tokens_out": usage.get("completion_tokens"),
        "wall_seconds": round(wall, 1),
        "receipts": receipt_check,
        "tests_unchanged": tests_unchanged,
        "heldout": heldout,
        "verify_detail": detail,
    }
    row["valid"] = task_valid(row)
    return row


def task_valid(row):
    """True when the row measures the model, False when the
    infrastructure died. budget_exhausted on calls/tokens/
    seconds/tool_executions is a legitimate model failure and
    counts. Transport death = retries-dimension exhaustion
    corroborated by provider_error events (the final provider
    calls all failed; the model never got to act). Runner
    crashes, interrupted/cancelled jobs, and provider-config
    fail-fasts are invalid attempts, never model failures."""
    err = str(row.get("error") or "")
    if err.startswith("runner:"):
        return False
    status = row.get("job_status")
    if status in ("interrupted", "cancelled"):
        return False
    if status == "failed" and "provider configuration error" in err:
        return False
    if status == "budget_exhausted":
        if row.get("exhausted_dimension") == "retries" \
                and (row.get("provider_errors") or 0) > 0:
            return False
        return True
    if row.get("tokens_in") is None \
            and (row.get("provider_errors") or 0) > 0:
        return False
    return True


def summarize(results):
    attempted = len(results)
    invalid = [r for r in results if r.get("valid") is False]
    results = [r for r in results if r.get("valid") is not False]
    total = len(results)
    passed = sum(1 for r in results if r["pass"])
    by_level = {}
    for r in results:
        lv = by_level.setdefault(r["level"], {"passed": 0, "total": 0})
        lv["total"] += 1
        lv["passed"] += 1 if r["pass"] else 0
    calls = sum(r.get("inference_calls") or 0 for r in results)
    parse_failures = sum(r["tool_parse_failures"] for r in results)
    tool_calls = sum(r["tool_calls"] for r in results)
    failed_calls = sum(r["failed_tool_calls"] for r in results)
    cliff = None
    for r in results:
        if not r["pass"]:
            cliff = "%s (%s, level %d)" % (r["id"], r["name"], r["level"])
            break
    return {
        "tasks_total": total,
        "tasks_attempted": attempted,
        "tasks_invalid": len(invalid),
        "invalid_ids": [r["id"] for r in invalid],
        "tasks_passed": passed,
        "pass_rate": round(passed / total, 3) if total else None,
        "by_level": {str(k): v for k, v in sorted(by_level.items())},
        "first_tool_correct_rate": round(
            sum(1 for r in results if r["first_tool_correct"]) / total, 3)
        if total else None,
        "key_tools_rate": round(
            sum(1 for r in results if r["key_tools_present"]) / total, 3)
        if total else None,
        "tool_calls_total": tool_calls,
        "failed_tool_call_rate": round(failed_calls / tool_calls, 3)
        if tool_calls else None,
        "tool_parse_failures_total": parse_failures,
        "parse_failure_rate_per_call": round(parse_failures / calls, 3)
        if calls else None,
        "tasks_with_loops": sum(
            1 for r in results if r["loop_corrections"] > 0),
        "mean_tokens_in": round(
            sum(r.get("tokens_in") or 0 for r in results) / total)
        if total else None,
        "mean_tokens_out": round(
            sum(r.get("tokens_out") or 0 for r in results) / total)
        if total else None,
        "mean_wall_seconds": round(
            sum(r["wall_seconds"] for r in results) / total, 1)
        if total else None,
        "difficulty_cliff": cliff,
    }


def write_results_md(result):
    path = os.path.join(RESULTS, "RESULTS.md")
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = [f.read().rstrip(), ""]
    m = result["model"]
    s = result["summary"]
    probe = result["server"].get("probe") or {}
    lines.append("## %s — %s" % (result["label"],
                                 result["started_at"]))
    lines.append("")
    lines.append(
        "- Model: `%s` (%s, sha256 `%s…`), ctx %d, LoRA: %s"
        % (m["name"], m.get("quant") or "?", m["sha256"][:12],
           result["server"]["ctx"],
           ("`%s`" % result["lora"]["name"]) if result.get("lora")
           else "none"))
    lines.append(
        "- Tool-call probe: structured=%s content_parsed=%s "
        "parse_failures=%s (%.1fs)"
        % (probe.get("structured_tool_calls"),
           probe.get("content_parsed_calls"),
           probe.get("content_parse_failures"),
           probe.get("elapsed_seconds") or -1))
    lines.append(
        "- Passed **%d/%d**; first-tool correct %.0f%%; key tools "
        "%.0f%%; parse failures %d (%.2f/call); failed tool calls "
        "%.0f%%; loops in %d task(s); cliff: %s"
        % (s["tasks_passed"], s["tasks_total"],
           100 * (s["first_tool_correct_rate"] or 0),
           100 * (s["key_tools_rate"] or 0),
           s["tool_parse_failures_total"],
           s["parse_failure_rate_per_call"] or 0,
           100 * (s["failed_tool_call_rate"] or 0),
           s["tasks_with_loops"], s["difficulty_cliff"]))
    lines.append("")
    lines.append("| Task | Lvl | Pass | Tools | Failed | Parse "
                 "fail | Loops | Calls | Tok in/out | Wall s |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in result["tasks"]:
        lines.append(
            "| %s %s | %d | %s | %d | %d | %d | %d | %s | %s/%s | %.0f |"
            % (r["id"], r["name"], r["level"],
               "PASS" if r["pass"] else "FAIL", r["tool_calls"],
               r["failed_tool_calls"], r["tool_parse_failures"],
               r["loop_corrections"], r["inference_calls"],
               r["tokens_in"], r["tokens_out"], r["wall_seconds"]))
    lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, help="GGUF path")
    ap.add_argument("--label", required=True)
    ap.add_argument("--lora", default=None, help="LoRA GGUF path")
    ap.add_argument("--port", type=int, default=11460)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--server-args", default="",
                    help="extra llama-server args, shell-split "
                         "(e.g. --chat-template-file PATH)")
    ap.add_argument("--tasks", default="",
                    help="comma-separated task ids (default: all)")
    ap.add_argument("--out", default=RESULTS)
    ap.add_argument("--root", default="",
                    help="run root (default: <out>/runs/<label>-<ts>)")
    args = ap.parse_args()

    if args.tasks:
        wanted = [t.strip() for t in args.tasks.split(",") if t.strip()]
        selected = [suite_tasks.TASKS_BY_ID[t] for t in wanted]
    else:
        selected = list(suite_tasks.TASKS)

    os.makedirs(args.out, exist_ok=True)
    stamp = int(time.time())
    run_root = args.root or os.path.join(
        args.out, "runs", "%s-%d" % (args.label, stamp))
    os.makedirs(run_root, exist_ok=True)
    out_path = os.path.join(
        args.out, "%s-%d.json" % (args.label, stamp))

    model_path = os.path.expanduser(args.model)
    result = {
        "label": args.label,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                    time.gmtime()),
        "model": {
            "path": model_path,
            "name": os.path.basename(model_path),
            "sha256": sha256_file(model_path),
            "bytes": os.path.getsize(model_path),
            "quant": ("Q4_K_M" if "Q4_K_M" in model_path else None),
        },
        "lora": ({"path": os.path.expanduser(args.lora),
                  "name": os.path.basename(args.lora),
                  "sha256": sha256_file(os.path.expanduser(args.lora))}
                 if args.lora else None),
        "budgets": BUDGETS,
        "harness": {
            "transport_timeout_s": TRANSPORT_TIMEOUT_S,
            "note": "suite-local raise over the product 180 s "
                    "transport timeout (CPU-sandbox first-token "
                    "latency); call/token budgets unchanged",
        },
        "server": {"ctx": args.ctx, "port": args.port,
                   "extra_args": args.server_args},
        "tasks": [],
    }

    _raise_transport_timeouts()
    import shlex
    server = LocalServer(
        model_path, args.port, ctx=args.ctx, lora=args.lora,
        log_path=os.path.join(run_root, "llama-server.log"),
        extra_args=shlex.split(args.server_args))
    try:
        server.start()
        result["server"]["binary"] = server.binary
        result["server"]["model_id"] = server.model_id
        result["server"]["lora_adapters"] = server.lora_adapters
        result["server"]["probe"] = server.probe_tool_call()
        print("probe:", json.dumps(result["server"]["probe"]),
              flush=True)

        from hub.engineering import router as _router
        profile_kwargs = {}
        if "role" in _router.ProviderProfile.__init__.__code__.co_varnames:
            profile_kwargs["role"] = "worker"
        profiles = [_router.ProviderProfile(
            "tool-usage-local", "http://127.0.0.1:%d/v1" % args.port,
            server.model_id, kind="local_llama", external=False,
            allow_private_data=True, priority=0,
            context_limit=args.ctx, **profile_kwargs)]

        for task in selected:
            print("== %s %s (level %d)"
                  % (task["id"], task["name"], task["level"]),
                  flush=True)
            try:
                r = run_task(task, profiles, run_root)
            except Exception as exc:
                r = {"id": task["id"], "name": task["name"],
                     "level": task["level"], "pass": False,
                     "valid": False, "provider_errors": 0,
                     "job_status": None, "exhausted_dimension": None,
                     "error": "runner: %s: %s"
                              % (type(exc).__name__, exc),
                     "tool_sequence": [], "tool_calls": 0,
                     "failed_tool_calls": 0, "tool_parse_failures": 0,
                     "loop_corrections": 0, "first_tool": None,
                     "first_tool_correct": False,
                     "key_tools_present": False,
                     "inference_calls": 0, "tokens_in": 0,
                     "tokens_out": 0, "wall_seconds": 0.0,
                     "verify_detail": "runner exception"}
            result["tasks"].append(r)
            print("   %s tools=%s calls=%s wall=%.0fs %s"
                  % ("PASS" if r["pass"] else "FAIL",
                     r["tool_sequence"], r["inference_calls"],
                     r["wall_seconds"],
                     (r.get("verify_detail") or "")[:120]),
                  flush=True)
            result["summary"] = summarize(result["tasks"])
            with open(out_path, "w") as f:
                json.dump(result, f, indent=2, default=str)
    finally:
        server.stop()

    result["summary"] = summarize(result["tasks"])
    with open(out_path, "w") as f:
        json.dump(result, f, indent=2, default=str)
    md_path = write_results_md(result)
    print(json.dumps(result["summary"], indent=2))
    print("result:", out_path)
    print("summary md:", md_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
