"""Execution cycle for the CETI code console.

OBJECTIVE -> PLAN -> TASK GRAPH -> SELECT MODEL -> SELECT TOOL ->
AUTHORIZE -> EXECUTE -> OBSERVE -> VERIFY -> CHECKPOINT -> CONTINUE

A final model message creates a claim and a ``reported`` state.
Only independent verifier success produces ``verified_complete``.
Budgets, leases, steering, loop detection, retries with error
diagnosis, model escalation, context compression, task/procedural
memory, and bounded sub-agent delegation all persist in SQLite.
"""
import hashlib
import json
import os
import time
import uuid

from . import context as _context
from . import executor as _executor
from . import planner as _planner
from . import policy as _policy
from . import receipts as _receipts
from . import router as _router
from . import tools as _tools
from . import verifier as _verifier

MAX_TOOL_CALLS_PER_TURN = 8
LOOP_REPEAT_LIMIT = 3
DEFAULT_BUDGETS = {"max_calls": 40, "max_output_tokens": 60000,
                   "max_seconds": 3600, "max_cost": None,
                   "max_retries": 2}


def _result_hash(result):
    raw = json.dumps(result, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _diagnose_error(error_text):
    text = str(error_text or "")
    if "not found" in text.lower() or "No such file" in text:
        return "Check the path with list_files/search_code before retrying."
    if "permission" in text.lower() or "denied" in text.lower():
        return "The action was denied by policy; choose an allowed approach or stop."
    if "syntax" in text.lower() or "SyntaxError" in text:
        return "Fix the syntax error shown, then re-run the check."
    if "timeout" in text.lower():
        return "The command timed out; split it into smaller steps."
    return "Inspect the error output, change the approach, and retry once."


class Runtime:
    def __init__(self, store, data_dir="", provider=None, profile=None,
                 owner=None, lease_ttl_s=180):
        self.store = store
        self.data_dir = data_dir or os.path.join(store.root, "regula-data")
        self.provider = provider  # Router | callable(request) | legacy callable(job)
        self.profile = profile or _policy.CapabilityProfile()
        self.owner = owner or ("worker-%s" % uuid.uuid4().hex[:8])
        self.lease_ttl_s = lease_ttl_s

    # ---- job creation -------------------------------------------------
    def create_job(self, goal, project_path=None, criteria=None,
                   budgets=None, disclosure_policy="local_only",
                   parent_job_id="", depth=0, profile=None,
                   plan_with_provider=True):
        profile = profile or self.profile
        criteria = _verifier.normalize_criteria(criteria)
        merged_budgets = dict(DEFAULT_BUDGETS)
        merged_budgets.update(budgets or {})
        config = {"budgets": merged_budgets,
                  "disclosure_policy": disclosure_policy,
                  "profile": profile.to_dict(),
                  "isolation": _executor.isolation_label()}
        job_id = self.store.create_job(
            goal, project_path=str(project_path or ""),
            parent_job_id=parent_job_id, depth=depth, config=config,
            criteria=criteria or [])
        workspace, _method = _executor.prepare_workspace(
            self.store, job_id, project_path)
        self.store.update_job(job_id, workspace=workspace)
        # Deterministic pre-steps: index + retrieval before any model call.
        _context.build_code_index(self.store, job_id, workspace)
        pre = _context.deterministic_pre_steps(self.store, job_id,
                                               workspace, goal)
        self.store.add_event(job_id, "deterministic_pre_steps",
                             "%d files, %d tests" % (pre["file_count"],
                                                     len(pre["test_files"])),
                             data={"retrieved_bytes": pre["retrieval"]["retrieved_bytes"],
                                   "retrieved_files": pre["retrieval"]["retrieved_files"]})
        guidance = _context.load_project_guidance(workspace, project_path)
        system_prompt = _context.build_system_prompt(guidance)
        provider_complete = None
        if plan_with_provider and self.provider is not None:
            provider_complete = lambda req: self._call_provider(
                req, job_id, profile, disclosure_policy, telemetry={
                    "context_tokens_est": _context.estimate_tokens(req.get("messages")),
                    "retrieved_bytes": pre["retrieval"]["retrieved_bytes"],
                    "retrieved_files": pre["retrieval"]["retrieved_files"],
                    "compaction_count": 0})
        tasks, source = _planner.plan_objective(
            goal, provider_complete=provider_complete,
            excerpts_text=_context.format_excerpts(pre["retrieval"]),
            criteria=criteria or [])
        self.store.add_event(job_id, "planned", source,
                             data={"tasks": [t["title"] for t in tasks]})
        id_map = {task["id"]: uuid.uuid4().hex for task in tasks}
        for task in tasks:
            self.store.create_task(
                job_id, task["title"], description=task["description"],
                depends_on=[id_map[d] for d in task["depends_on"]
                            if d in id_map],
                criteria=task["criteria"],
                complexity=task["complexity"], task_id=id_map[task["id"]])
        excerpt_text = _context.format_excerpts(pre["retrieval"])
        user_content = "Objective: %s" % goal
        if excerpt_text:
            user_content += "\n\nTargeted retrieved excerpts:\n" + excerpt_text
        messages = [{"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}]
        self.store.update_job(job_id, messages=messages)
        return job_id

    # ---- provider plumbing ---------------------------------------------
    def _call_provider(self, request, job_id, profile, disclosure_policy,
                       telemetry=None, task_id=""):
        telemetry = telemetry or {}
        request = dict(request)
        request.setdefault("job_id", job_id)
        request.setdefault("disclosure_policy", disclosure_policy)
        request.setdefault("allow_escalation", profile.allow_escalation)
        request.setdefault("context_tokens_est",
                           telemetry.get("context_tokens_est"))
        provider = self.provider
        if provider is None:
            router = _router.Router(store=self.store)
            result = router.complete(request)
        elif isinstance(provider, _router.Router):
            if provider.store is None:
                provider.store = self.store
            result = provider.complete(request)
        else:
            result = self._call_callable_provider(provider, request, job_id)
        usage = result.get("usage") or {}
        self.store.record_usage(
            job_id, provider=result.get("provider", ""),
            model=result.get("model", ""),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
            latency_s=result.get("latency_s"),
            tokens_per_sec=result.get("tokens_per_sec"),
            context_tokens_est=telemetry.get("context_tokens_est"),
            context_utilization=result.get("context_utilization"),
            retrieved_bytes=telemetry.get("retrieved_bytes", 0),
            retrieved_files=telemetry.get("retrieved_files", 0),
            compaction_count=telemetry.get("compaction_count", 0),
            cost=result.get("cost"),
            routing_reason=result.get("routing_reason", ""),
            task_id=task_id)
        job = self.store.get_job(job_id)
        agg = dict(job["usage"] or {})
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(key), int):
                agg[key] = agg.get(key, 0) + usage[key]
        self.store.update_job(job_id, usage=agg)
        return result

    def _call_callable_provider(self, provider, request, job_id):
        """Support complete(request)->dict and legacy (job)->(msg,usage)."""
        try:
            result = provider(request)
        except TypeError:
            result = None
        if isinstance(result, dict) and "message" in result:
            result.setdefault("usage", {})
            result.setdefault("provider", "callable")
            result.setdefault("model", "")
            result.setdefault("routing_reason", "injected provider callable")
            return result
        if isinstance(result, tuple) and len(result) == 2:
            message, usage = result
            return {"message": _router._normalize_message(message),
                    "usage": _router._normalize_usage(usage),
                    "provider": "legacy", "model": "",
                    "routing_reason": "legacy provider(job) adapter"}
        # Legacy shape: provider(job_dict) -> (msg, usage).
        job = self.store.get_job(job_id)
        legacy_job = {"id": job_id, "goal": job["goal"],
                      "messages": request.get("messages") or job["messages"],
                      "tools": request.get("tools"),
                      "max_output": request.get("max_tokens") or 1024,
                      "base": (job["config"] or {}).get("base", ""),
                      "model": (job["config"] or {}).get("model", ""),
                      "key_env": (job["config"] or {}).get("key_env", "")}
        message, usage = provider(legacy_job)
        return {"message": _router._normalize_message(message),
                "usage": _router._normalize_usage(usage),
                "provider": "legacy", "model": legacy_job["model"],
                "routing_reason": "legacy provider(job) adapter"}

    # ---- control ---------------------------------------------------------
    def pause(self, job_id):
        job = self.store.get_job(job_id)
        if job and job["status"] in ("running", "queued", "waiting_approval"):
            self.store.set_status(job_id, "paused")
        return self.store.get_job(job_id)

    def resume(self, job_id):
        job = self.store.get_job(job_id)
        if job and job["status"] in ("paused", "interrupted", "waiting_approval"):
            self.store.set_status(job_id, "queued")
            return self.run_job(job_id)
        return job

    def cancel(self, job_id):
        job = self.store.get_job(job_id)
        if job is None:
            return None
        if job["status"] == "running":
            self.store.set_status(job_id, "cancelling")
        elif job["status"] not in ("cancelled", "verified_complete",
                                   "reported", "failed"):
            self.store.set_status(job_id, "cancelled")
        return self.store.get_job(job_id)

    def steer(self, job_id, message):
        return self.store.add_steering(job_id, message)

    def approve(self, approval_id, approved=True):
        return self.store.decide_approval(approval_id, approved)

    def verify_job(self, job_id):
        job = self.store.get_job(job_id)
        if job is None:
            return None
        workspace = job["workspace"]
        all_verified = True
        any_task = False
        for task in self.store.list_tasks(job_id):
            any_task = True
            outcome = _verifier.verify_criteria(
                self.store, job_id, workspace, task["criteria"],
                task_id=task["id"], claim_text=job.get("report") or "",
                data_dir=self.data_dir)
            if outcome["verified"]:
                self.store.update_task(task["id"], status="verified_complete")
                self._record_procedure(job, task)
            else:
                all_verified = False
        if any_task and all_verified:
            self.store.set_status(job_id, "verified_complete")
        return self.store.get_job(job_id)

    # ---- delegation --------------------------------------------------------
    def delegate(self, parent_job_id, goal, max_calls=None, criteria=None,
                 requested_profile=None, run_child=True):
        parent = self.store.get_job(parent_job_id)
        if parent is None:
            return {"ok": False, "error": "parent job not found"}
        parent_profile = _policy.CapabilityProfile.from_dict(
            (parent["config"] or {}).get("profile") or {})
        depth = int(parent.get("depth") or 0) + 1
        if depth > parent_profile.max_depth:
            self.store.add_event(parent_job_id, "authorization_denied",
                                 "delegation depth %d exceeds max %d" % (depth, parent_profile.max_depth))
            return {"ok": False, "error": "delegation depth bound exceeded",
                    "depth": depth}
        parent_budgets = dict((parent["config"] or {}).get("budgets") or DEFAULT_BUDGETS)
        remaining_calls = max(0, int(parent_budgets.get("max_calls") or 0) - int(parent.get("calls") or 0))
        child_calls = remaining_calls if max_calls is None else min(int(max_calls), remaining_calls)
        child_budgets = dict(parent_budgets)
        child_budgets["max_calls"] = child_calls
        child_profile = parent_profile
        if requested_profile is not None:
            child_profile = parent_profile.intersect(requested_profile)
        child_id = self.create_job(
            goal, criteria=criteria or [], budgets=child_budgets,
            disclosure_policy=(parent["config"] or {}).get("disclosure_policy", "local_only"),
            parent_job_id=parent_job_id, depth=depth, profile=child_profile,
            plan_with_provider=False)
        self.store.add_event(parent_job_id, "delegated", goal[:300],
                             data={"child_job_id": child_id, "depth": depth,
                                   "max_calls": child_calls})
        result = {"ok": True, "child_job_id": child_id, "depth": depth,
                  "max_calls": child_calls,
                  "profile": child_profile.to_dict()}
        if run_child:
            child = self.run_job(child_id)
            result["child_status"] = child["status"] if child else "unknown"
        return result

    # ---- memory -------------------------------------------------------------
    def _record_procedure(self, job, task):
        steps = []
        for row in self.store.journal_list(job["id"]):
            if row.get("task_id") == task["id"] and row.get("status") == "finished":
                steps.append({"tool": row["tool"],
                              "args_hash": row["args_hash"],
                              "result_hash": row["result_hash"]})
        evidence = [e["id"] for e in self.store.list_evidence(job["id"], task["id"])]
        self.store.add_procedure(task["title"], steps, job_id=job["id"],
                                 task_id=task["id"], evidence=evidence)
        self.store.add_task_memory(job["id"], "verified: %s" % task["title"],
                                   kind="procedure", task_id=task["id"],
                                   data={"steps": steps})
        self._vector_memory_write(job, task)

    def _vector_memory_write(self, job, task):
        """Fail-soft write into the CETI vector memory when an
        embedding server is reachable."""
        try:
            from .. import memory as _memory
            from .. import servers as _servers
            from ..identity import ensure_identity
            text = "Verified task: %s. Goal: %s" % (task["title"], job["goal"])
            embedding = _servers.embed_text(text)
            if not embedding:
                return False
            ident = ensure_identity(self.data_dir)
            conn = _memory.connect(self.data_dir)
            try:
                _memory.add(conn, ident.hash, text, embedding,
                            source="engineering", tags=job["id"],
                            model="ceti-code-console")
            finally:
                conn.close()
            return True
        except Exception:
            return False

    # ---- execution -----------------------------------------------------------
    def _budget_exceeded(self, job, started_at):
        budgets = (job["config"] or {}).get("budgets") or DEFAULT_BUDGETS
        if int(job.get("calls") or 0) >= int(budgets.get("max_calls") or 0):
            return "provider call budget exhausted"
        usage = job.get("usage") or {}
        max_out = budgets.get("max_output_tokens")
        if max_out is not None and isinstance(usage.get("completion_tokens"), int) \
                and usage["completion_tokens"] >= int(max_out):
            return "output token budget exhausted"
        max_seconds = budgets.get("max_seconds")
        if max_seconds is not None and started_at and time.time() - started_at > float(max_seconds):
            return "time budget exhausted"
        max_cost = budgets.get("max_cost")
        if max_cost is not None:
            totals = self.store.usage_totals(job["id"])
            if totals.get("cost") is not None and totals["cost"] >= float(max_cost):
                return "cost budget exhausted"
        return ""

    def run_job(self, job_id):
        job = self.store.get_job(job_id)
        if job is None:
            raise ValueError("job not found: %s" % job_id)
        if job["status"] in ("verified_complete", "cancelled"):
            return job
        if job["status"] == "reported":
            return job
        if not self.store.acquire_lease(job_id, self.owner,
                                        ttl_s=self.lease_ttl_s):
            self.store.add_event(job_id, "lease_denied",
                                 "another worker holds the lease")
            return self.store.get_job(job_id)
        started_at = time.time()
        try:
            return self._run_job_inner(job_id, started_at)
        except _router.PrivacyBlocked as e:
            self.store.set_status(job_id, "failed", error=str(e))
            return self.store.get_job(job_id)
        except Exception as e:
            self.store.set_status(job_id, "interrupted",
                                  error=type(e).__name__)
            return self.store.get_job(job_id)
        finally:
            self.store.release_lease(job_id, self.owner)

    def _run_job_inner(self, job_id, started_at):
        job = self.store.get_job(job_id)
        config = job["config"] or {}
        profile = _policy.CapabilityProfile.from_dict(config.get("profile") or {})
        disclosure = config.get("disclosure_policy") or "local_only"
        workspace = job["workspace"]
        if not workspace or not os.path.isdir(workspace):
            workspace, _m = _executor.prepare_workspace(self.store, job_id,
                                                       job.get("project_path"))
            self.store.update_job(job_id, workspace=workspace)
        self.store.set_status(job_id, "running")
        tasks = self.store.list_tasks(job_id)
        if not tasks:
            self.store.create_task(job_id, job["goal"][:300],
                                   criteria=job.get("criteria") or [])
            tasks = self.store.list_tasks(job_id)
        ordered = _planner.topological_order(
            [{"id": t["id"], "depends_on": [d for d in t["depends_on"]
                                            if d in {x["id"] for x in tasks}]}
             for t in tasks])
        task_by_id = {t["id"]: t for t in tasks}
        messages = list(job["messages"] or [])
        if not messages:
            guidance = _context.load_project_guidance(workspace,
                                                      job.get("project_path"))
            messages = [{"role": "system",
                         "content": _context.build_system_prompt(guidance)},
                        {"role": "user", "content": "Objective: %s" % job["goal"]}]
        all_verified = True
        for order_entry in ordered:
            task = task_by_id[order_entry["id"]]
            if task["status"] == "verified_complete":
                continue
            outcome = self._run_task(job_id, task, messages, profile,
                                     disclosure, started_at)
            messages = outcome["messages"]
            if outcome["status"] == "verified_complete":
                continue
            all_verified = False
            if outcome["status"] in ("waiting_approval", "paused",
                                     "cancelled", "budget_exhausted",
                                     "interrupted", "failed"):
                return self.store.get_job(job_id)
            # reported: continue with remaining tasks.
        job = self.store.get_job(job_id)
        if all_verified and self.store.list_tasks(job_id):
            self.store.set_status(job_id, "verified_complete",
                                  report=job.get("report") or "")
        else:
            self.store.set_status(job_id, "reported",
                                  report=job.get("report") or "")
        return self.store.get_job(job_id)

    def _run_task(self, job_id, task, messages, profile, disclosure,
                  started_at):
        task_id = task["id"]
        self.store.update_task(task_id, status="running")
        budgets = ((self.store.get_job(job_id)["config"] or {}).get("budgets")
                   or DEFAULT_BUDGETS)
        max_retries = int(budgets.get("max_retries") or 0)
        failures = 0
        retries = 0
        step = 0
        loop_signatures = []
        loop_corrections = 0
        last_result_hash = ""
        # Resume path: a tool group persisted as pending (approval
        # wait or crash) is re-authorized and executed before the
        # next provider call. Journal idempotency still prevents
        # replaying a finished or unknown non-idempotent call.
        pending = list(self.store.get_job(job_id).get("pending") or [])
        if pending:
            outcome = self._execute_tool_group(
                job_id, task, pending, messages, profile, 1,
                {"provider": "", "model": ""})
            messages = outcome["messages"]
            if outcome["status"] == "waiting_approval":
                self.store.set_status(job_id, "waiting_approval")
                self.store.update_task(task_id, status="waiting_approval")
                return {"status": "waiting_approval", "messages": messages}
            self.store.update_job(job_id, pending=[], messages=messages)
            step = 1
        while True:
            job = self.store.get_job(job_id)
            if job["status"] == "cancelling":
                self.store.set_status(job_id, "cancelled")
                self.store.update_task(task_id, status="cancelled")
                return {"status": "cancelled", "messages": messages}
            if job["status"] == "paused":
                self.store.update_task(task_id, status="paused")
                return {"status": "paused", "messages": messages}
            self.store.heartbeat(job_id, self.owner, ttl_s=self.lease_ttl_s)
            # Steering applies at step boundaries only.
            for steer_msg in self.store.pop_steering(job_id):
                messages.append({"role": "user",
                                 "content": "[operator steering] %s" % steer_msg})
                self.store.add_event(job_id, "steering_applied",
                                     steer_msg[:300], task_id=task_id)
            exceeded = self._budget_exceeded(job, started_at)
            if exceeded:
                self.store.set_status(job_id, "budget_exhausted", error=exceeded)
                self.store.update_task(task_id, status="budget_exhausted")
                return {"status": "budget_exhausted", "messages": messages}
            # Targeted retrieval + compaction before the model call.
            retrieval = _context.targeted_retrieval(
                self.store, job_id, job["workspace"], task["title"])
            task_state = "job=%s task=%s step=%d failures=%d" % (
                job_id, task["title"], step, failures)
            context_messages, telemetry = _context.build_context(
                messages[0]["content"] if messages and messages[0].get("role") == "system" else _context.SYSTEM_POLICY,
                task_state, task["criteria"], messages[1:] if messages else [],
                retrieval=retrieval)
            # Reserve the call before the provider request (crash-safe).
            self.store.update_job(job_id, calls=int(job.get("calls") or 0) + 1,
                                  messages=messages)
            step += 1
            request = {"messages": context_messages,
                       "tools": _tools.tool_schemas(),
                       "max_tokens": 1024, "temperature": 0.2,
                       "complexity": task.get("complexity") or "normal",
                       "failures": failures,
                       "has_private_data": telemetry.get("has_private_data")}
            try:
                result = self._call_provider(request, job_id, profile,
                                             disclosure,
                                             telemetry=telemetry,
                                             task_id=task_id)
            except _router.PrivacyBlocked:
                raise
            except Exception as e:
                failures += 1
                retries += 1
                self.store.add_event(job_id, "provider_error",
                                     type(e).__name__, task_id=task_id)
                if retries > max_retries:
                    self.store.set_status(job_id, "interrupted",
                                          error=type(e).__name__)
                    self.store.update_task(task_id, status="interrupted")
                    return {"status": "interrupted", "messages": messages}
                continue
            message = result["message"]
            calls = message.get("tool_calls") or []
            if len(calls) > MAX_TOOL_CALLS_PER_TURN:
                self.store.set_status(job_id, "failed",
                                      error="too many tool calls in one response")
                self.store.update_task(task_id, status="failed")
                return {"status": "failed", "messages": messages}
            assistant = {"role": "assistant", "content": message.get("content")}
            if calls:
                ids = set()
                valid = True
                for c in calls:
                    fn = c.get("function") or {}
                    if not c.get("id") or c["id"] in ids or not isinstance(fn.get("arguments"), str):
                        valid = False
                    ids.add(c.get("id"))
                if not valid:
                    self.store.set_status(job_id, "failed",
                                          error="malformed tool call")
                    self.store.update_task(task_id, status="failed")
                    return {"status": "failed", "messages": messages}
                assistant["tool_calls"] = calls
            messages.append(assistant)
            self.store.update_job(job_id, messages=messages)
            if not calls:
                claim_text = message.get("content") or ""
                self.store.add_claim(job_id, claim_text, task_id=task_id)
                self.store.update_job(job_id, report=claim_text,
                                      messages=messages)
                outcome = _verifier.verify_criteria(
                    self.store, job_id, job["workspace"], task["criteria"],
                    task_id=task_id, claim_text=claim_text,
                    data_dir=self.data_dir)
                self.store.add_event(
                    job_id, "verification",
                    "verified" if outcome["verified"] else outcome["reason"],
                    task_id=task_id)
                if outcome["verified"]:
                    self.store.update_task(task_id, status="verified_complete",
                                           result=claim_text)
                    job_now = self.store.get_job(job_id)
                    self._record_procedure(job_now, task)
                    self._checkpoint(job_id, task_id, step, messages)
                    return {"status": "verified_complete", "messages": messages}
                self.store.update_task(task_id, status="reported",
                                       result=claim_text)
                self._checkpoint(job_id, task_id, step, messages)
                return {"status": "reported", "messages": messages}
            # Execute the tool group.
            tool_outcome = self._execute_tool_group(
                job_id, task, calls, messages, profile, step, result)
            messages = tool_outcome["messages"]
            if tool_outcome["status"] == "waiting_approval":
                self.store.set_status(job_id, "waiting_approval")
                self.store.update_task(task_id, status="waiting_approval")
                return {"status": "waiting_approval", "messages": messages}
            if tool_outcome["status"] == "cancelled":
                return {"status": "cancelled", "messages": messages}
            # Loop detection: same tool+args+result repeated.
            signature = tool_outcome["signature"]
            if signature == (loop_signatures[-1] if loop_signatures else None):
                loop_signatures.append(signature)
            else:
                loop_signatures = [signature]
            if tool_outcome["result_hash"] == last_result_hash and signature:
                pass  # identical result reinforces the signature count
            last_result_hash = tool_outcome["result_hash"]
            if len(loop_signatures) >= LOOP_REPEAT_LIMIT:
                if loop_corrections == 0:
                    loop_corrections += 1
                    loop_signatures = []
                    messages.append({"role": "user", "content":
                                     "[loop correction] The same tool call "
                                     "produced the same result repeatedly. "
                                     "Change the approach: use a different "
                                     "tool, different arguments, or finish "
                                     "with a summary."})
                    self.store.add_event(job_id, "loop_correction",
                                         signature, task_id=task_id)
                    self.store.update_job(job_id, messages=messages)
                    failures += 1
                    continue
                self.store.add_event(job_id, "loop_detected", signature,
                                     task_id=task_id)
                self.store.set_status(job_id, "paused",
                                      error="loop detected: no progress")
                self.store.update_task(task_id, status="paused")
                return {"status": "paused", "messages": messages}
            if tool_outcome["had_error"]:
                failures += 1
                retries += 1
                messages.append({"role": "user", "content":
                                 "[error diagnosis] %s" % _diagnose_error(tool_outcome["error_text"])})
                if retries > max_retries + 2:
                    self.store.set_status(job_id, "failed",
                                          error="tool retries exhausted")
                    self.store.update_task(task_id, status="failed")
                    return {"status": "failed", "messages": messages}
            else:
                failures = 0
            self._checkpoint(job_id, task_id, step, messages)

    def _checkpoint(self, job_id, task_id, step, messages):
        job = self.store.get_job(job_id)
        snapshot = {}
        workspace = job["workspace"]
        for rel, full in _context.iter_workspace_files(workspace, max_files=200):
            try:
                with open(full, "rb") as f:
                    snapshot[rel] = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                continue
        self.store.add_checkpoint(
            job_id, step,
            state={"messages_hash": _result_hash(messages),
                   "calls": job.get("calls")},
            snapshot=snapshot, task_id=task_id)
        self.store.update_job(job_id, messages=messages)

    def _execute_tool_group(self, job_id, task, calls, messages, profile,
                            step, provider_result):
        job = self.store.get_job(job_id)
        workspace = job["workspace"]
        signatures = []
        result_hashes = []
        had_error = False
        error_text = ""
        # Checkpoint (file-hash snapshot) before any mutation in
        # this group; write tools additionally snapshot the exact
        # files they touch.
        mutating = any(
            _policy.classify((c.get("function") or {}).get("name") or "",
                             {})[0] in ("workspace_write",
                                        "execute_workspace", "network",
                                        "host_privileged")
            for c in calls)
        if mutating:
            self._checkpoint(job_id, task["id"], step, messages)
        for call in calls:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {"_raw": args}
            except Exception:
                args = {"_raw": fn.get("arguments") or ""}
            decision = _policy.authorize(
                name, args, job_id, profile, store=self.store,
                isolation=_executor.isolation_label())
            if decision.needs_approval:
                approval = self.store.find_approval(job_id, decision.digest)
                if approval is None or approval["status"] not in ("pending", "approved"):
                    approval = self.store.create_approval(
                        job_id, decision.digest, tool=name,
                        category=decision.category, target=decision.target,
                        task_id=task["id"])
                self.store.add_event(
                    job_id, "approval_required", name, task_id=task["id"],
                    data={"approval_id": approval["id"],
                          "category": decision.category})
                # Persist pending call so resume re-authorizes it.
                self.store.update_job(job_id, pending=[call],
                                      messages=messages)
                return {"status": "waiting_approval", "messages": messages,
                        "signature": "", "result_hash": "",
                        "had_error": False, "error_text": ""}
            approval_consumed = decision.allowed and decision.category in _policy.APPROVAL_CATEGORIES
            if not decision.allowed:
                self.store.add_event(
                    job_id, "authorization_denied", decision.reason,
                    task_id=task["id"],
                    data={"tool": name, "category": decision.category})
                result = {"ok": False, "error": "denied: " + decision.reason,
                          "category": decision.category}
                had_error = True
                error_text = decision.reason
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id"),
                                 "content": json.dumps(result)[:14000]})
                signatures.append("%s:%s" % (name, _result_hash(args)))
                result_hashes.append(_result_hash(result))
                continue
            idem_key = "%s:%s:%d:%s:%s" % (job_id, task["id"], step, name,
                                           _result_hash(args)[:16])
            journal, created = self.store.journal_start(
                job_id, name, _policy.redact_value(args), idem_key,
                idempotent=decision.idempotent, task_id=task["id"])
            if not created and journal["status"] == "finished":
                result = json.loads(journal["result_json"] or "{}")
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id"),
                                 "content": json.dumps(result)[:14000]})
                signatures.append("%s:%s" % (name, _result_hash(args)))
                result_hashes.append(journal["result_hash"])
                continue
            if not created and journal["status"] in ("started", "unknown"):
                # Crash left this call unfinished. Never blindly
                # replay a non-idempotent action.
                if not decision.idempotent:
                    result = {"ok": False, "unknown": True,
                              "error": "previous execution outcome unknown; "
                                       "non-idempotent tool not replayed"}
                    self.store.add_event(job_id, "tool_unknown_not_replayed",
                                         name, task_id=task["id"])
                    messages.append({"role": "tool",
                                     "tool_call_id": call.get("id"),
                                     "content": json.dumps(result)[:14000]})
                    signatures.append("%s:%s" % (name, _result_hash(args)))
                    result_hashes.append(_result_hash(result))
                    had_error = True
                    error_text = result["error"]
                    continue
                # Idempotent: safe to execute again under the same key.
            ctx = _tools.ToolContext(
                workspace, store=self.store, job_id=job_id,
                task_id=task["id"], step=step, data_dir=self.data_dir,
                profile=profile,
                cancel_check=lambda: (self.store.get_job(job_id) or {}).get("status") == "cancelling",
                approval_consumed=bool(approval_consumed),
                delegate=lambda a: self.delegate(
                    job_id, a.get("goal") or "",
                    max_calls=a.get("max_calls"),
                    criteria=a.get("criteria") or []),
                verify=lambda a: _verifier.verify_criteria(
                    self.store, job_id, workspace,
                    a.get("criteria") or task["criteria"],
                    task_id=task["id"], data_dir=self.data_dir))
            try:
                result = _tools.execute_tool(ctx, name, args)
            except Exception as e:
                result = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            result = _policy.redact_value(result)
            exit_status = "ok" if result.get("ok") else "error"
            if result.get("exit_code") is not None:
                exit_status = "exit:%s" % result.get("exit_code")
            self.store.journal_finish(idem_key, result, exit_status=exit_status)
            artifact_hashes = [result["sha256"]] if result.get("sha256") else []
            try:
                _receipts.issue_receipt(
                    self.store, self.data_dir, job_id, idem_key, tool=name,
                    task_id=task["id"], step=step,
                    provider=provider_result.get("provider", ""),
                    model=provider_result.get("model", ""),
                    policy_decision=decision.to_dict(),
                    exit_status=exit_status,
                    artifact_hashes=artifact_hashes,
                    detail=str(result.get("error") or result.get("path") or "")[:300])
            except Exception:
                self.store.add_event(job_id, "receipt_failed", name,
                                     task_id=task["id"])
            if not result.get("ok"):
                had_error = True
                error_text = str(result.get("error") or result.get("stderr") or "")
            messages.append({"role": "tool", "tool_call_id": call.get("id"),
                             "content": json.dumps(result, default=str)[:14000]})
            self.store.update_job(job_id, messages=messages, pending=[])
            signatures.append("%s:%s" % (name, _result_hash(args)))
            result_hashes.append(_result_hash(result))
        signature = "|".join(signatures)
        combined_hash = _result_hash(result_hashes)
        return {"status": "ok", "messages": messages,
                "signature": signature + ":" + combined_hash[:12],
                "result_hash": combined_hash,
                "had_error": had_error, "error_text": error_text}
