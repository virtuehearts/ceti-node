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
import re
import time
import uuid

from . import assisted as _assisted
from . import context as _context
from . import conversation as _conversation
from . import embeddings as _embeddings
from . import executor as _executor
from . import planner as _planner
from . import policy as _policy
from . import predictive as _predictive
from . import receipts as _receipts
from . import router as _router
from . import tools as _tools
from . import verifier as _verifier

MAX_TOOL_CALLS_PER_TURN = 8
LOOP_REPEAT_LIMIT = 3

# Mission budget presets (Phase A.1). ``standard`` replaces the
# old restrictive 12-call bridge default. Explicit budgets passed
# to create_job override preset fields key by key, so legacy
# bridge payloads ({max_calls, max_output_tokens, max_cost}) keep
# working on top of the preset. max_cost None = unpriced (local
# inference); cost only exhausts when a priced provider reported
# actual cost.
BUDGET_PRESETS = {
    "quick": {"max_calls": 15, "max_input_tokens": 60000,
              "max_output_tokens": 20000, "max_cost": None,
              "max_seconds": 900, "max_tool_executions": 40,
              "max_retries": 1, "max_concurrent_workers": 1},
    "standard": {"max_calls": 60, "max_input_tokens": 400000,
                 "max_output_tokens": 120000, "max_cost": None,
                 "max_seconds": 7200, "max_tool_executions": 200,
                 "max_retries": 3, "max_concurrent_workers": 2},
    "deep": {"max_calls": 250, "max_input_tokens": 2000000,
             "max_output_tokens": 600000, "max_cost": None,
             "max_seconds": 28800, "max_tool_executions": 1000,
             "max_retries": 5, "max_concurrent_workers": 4},
}
DEFAULT_BUDGET_PRESET = "standard"
DEFAULT_BUDGETS = dict(BUDGET_PRESETS[DEFAULT_BUDGET_PRESET])

_BUDGET_MESSAGES = {
    "calls": "provider call budget exhausted",
    "input_tokens": "input token budget exhausted",
    "output_tokens": "output token budget exhausted",
    "cost": "cost budget exhausted",
    "seconds": "time budget exhausted",
    "tool_executions": "tool execution budget exhausted",
    "retries": "retry budget exhausted",
    "concurrent_workers": "concurrent worker budget exhausted",
}

_COMPILE_FAILURE_MARKERS = (
    "syntaxerror", "syntax error", "compilation failed",
    "compile failed", "compile error", "build failed",
    "tests failed", "test failed", "failures=", "assertionerror",
)


def resolve_budgets(budget_preset=DEFAULT_BUDGET_PRESET, budgets=None):
    """Preset + explicit overrides -> full budget dict.

    ``budget_preset=None`` means the default preset; ``"custom"``
    starts from the default preset and lets ``budgets`` define
    every field it cares about. Unknown preset names are an
    operator error, raised loudly instead of silently widening
    or narrowing a mission.
    """
    name = budget_preset or DEFAULT_BUDGET_PRESET
    if name == "custom":
        merged = dict(DEFAULT_BUDGETS)
    elif name in BUDGET_PRESETS:
        merged = dict(BUDGET_PRESETS[name])
    else:
        raise ValueError("unknown budget preset: %r" % (name,))
    merged.update(budgets or {})
    return name, merged


def _is_compile_failure(error_text):
    text = str(error_text or "").lower()
    return any(marker in text for marker in _COMPILE_FAILURE_MARKERS)


def _is_transport_error(exc):
    """True for provider transport failures (server down/slow)."""
    text = "%s %s" % (type(exc).__name__, exc)
    return any(token in text for token in (
        "URLError", "TimeoutError", "timed out", "ConnectionError",
        "Connection refused", "Connection reset", "RemoteDisconnected",
        "BrokenPipeError"))


def _is_loading_error(exc):
    """True when the provider is up but still loading its model.

    Local servers answer 503 "Loading model" while weights load
    (minutes under memory pressure). That is a readiness state,
    not a failure: waiting it out must not burn the retry
    budget the way real provider failures do.
    """
    if getattr(exc, "status", None) == 503:
        return True
    text = str(exc or "").lower()
    return ("loading model" in text or "model is loading" in text
            or "unavailable_error" in text)


def _is_context_overflow(error_text):
    text = str(error_text or "").lower()
    return "context" in text and any(
        marker in text for marker in
        ("length", "exceed", "too long", "overflow", "window", "limit"))


_VOLATILE_RESULT_KEYS = {"duration_s", "latency_s", "ttft_s",
                         "prompt_ms", "tokens_per_sec",
                         "prompt_per_second", "started_at",
                         "finished_at", "timestamp", "elapsed_s"}


_VOLATILE_TEXT_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:ms|µs|us|ns|s|sec|secs|second|seconds)\b"
    r"|\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?")


def _normalize_volatile(value):
    """Strip timing/timestamp noise from strings before hashing.

    Test runners embed elapsed time in their output text
    ("Ran 13 tests in 0.042s"); without normalization every
    repeat hashes differently and loop detection never trips.
    """
    if isinstance(value, str):
        return _VOLATILE_TEXT_RE.sub("<t>", value)
    if isinstance(value, dict):
        return {k: _normalize_volatile(v) for k, v in value.items()
                if k not in _VOLATILE_RESULT_KEYS}
    if isinstance(value, (list, tuple)):
        return [_normalize_volatile(v) for v in value]
    return value


def _result_hash(result):
    """Hash of a tool result for loop detection. Volatile
    timing fields are excluded: an identical call producing
    identical output in 0.41s vs 0.43s is the same spin, and
    hashing the duration would hide the loop forever."""
    raw = json.dumps(_normalize_volatile(result), sort_keys=True,
                     default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _tool_content(name, result):
    """Tool-result message content, fenced as untrusted data.

    Tool output (file contents, web pages, command output) is
    data, never instructions: wrap_untrusted marks it so planted
    text in a repository file or web page cannot steer the model
    into treating it as a command, and redacts secret-shaped
    values on the way into model context.
    """
    return _policy.wrap_untrusted(
        json.dumps(result, default=str)[:8000], source=name)


def _diagnose_error(error_text):
    text = str(error_text or "")
    low = text.lower()
    if "modulenotfounderror" in low or "importerror" in low \
            or "no module named" in low:
        return ("That module does not exist in the workspace. "
                "Tools are invoked as tool calls, not imported. "
                "Inspect the actual files with list_files/read_file "
                "and work on those.")
    if "not installed or not on path" in low or "missing_binary" in low:
        return ("That binary is not available. Use an available "
                "interpreter or tool instead (for example python3, "
                "or a dedicated tool such as run_tests/read_file).")
    if "not valid json" in low or "truncated" in low:
        return ("The tool call's arguments were cut off. Split "
                "large content into several smaller calls: write "
                "the file in parts (an initial write_file, then "
                "edit_file appends), each well under the output "
                "limit.")
    if "path escapes workspace" in low or "symlink not permitted" in low:
        return ("That path is outside the job workspace or uses "
                "a form the workspace rejects. Use a "
                "workspace-relative path exactly as list_files "
                "shows it (for example app/inventory.py). Test "
                "files are evidence, not edit targets: fix the "
                "application code so the tests pass.")
    if "old_text" in low or "not found in" in low and "edit" in low:
        return ("The edit did not match the file's current "
                "content. read_file the target first and copy "
                "old_text exactly from what it shows.")
    if "not found" in low or "No such file" in text:
        return "Check the path with list_files/search_code before retrying."
    if "permission" in low or "denied" in low:
        return "The action was denied by policy; choose an allowed approach or stop."
    if "syntax" in low or "SyntaxError" in text:
        return "Fix the syntax error shown, then re-run the check."
    if "timeout" in low:
        return "The command timed out; split it into smaller steps."
    return "Inspect the error output, change the approach, and retry once."


class Runtime:
    def __init__(self, store, data_dir="", provider=None, profile=None,
                 owner=None, lease_ttl_s=180, capability_fetcher=None,
                 embedding_client=None):
        self.store = store
        self.data_dir = data_dir or os.path.join(store.root, "regula-data")
        self.provider = provider  # Router | callable(request) | legacy callable(job)
        self.profile = profile or _policy.CapabilityProfile()
        self.owner = owner or ("worker-%s" % uuid.uuid4().hex[:8])
        self.lease_ttl_s = lease_ttl_s
        # Injectable download seam for capability installs (tests
        # supply a local fixture fetcher; production uses HTTPS).
        self.capability_fetcher = capability_fetcher
        self._capability_attempts = {}
        # Embedding-assist engine (lazy). ``embedding_client``
        # is the test seam; production builds the fail-soft
        # client for the local embedding server.
        self._embedding_client = embedding_client
        self._assist = None
        self._predictive = None
        # Provider currently serving each job (mid-mission switch
        # tracking). Mirrored into job config so a restart knows
        # what the next switch switches *from*; identity, memory,
        # and task state never live here — they stay in the store.
        self._current_provider = {}

    # ---- embedding assist ------------------------------------------------
    def _assist_engine(self):
        if self._assist is None:
            self._assist = _embeddings.AssistEngine(
                self.store, client=self._embedding_client)
        return self._assist

    def _assist_enabled(self, job):
        return _embeddings.AssistEngine.enabled_for(job)

    def _assist_for_job(self, job):
        """The assist engine when this job has assist on, else None."""
        return self._assist_engine() if self._assist_enabled(job) else None

    # ---- predictive routing --------------------------------------------
    def _predictive_engine(self):
        if self._predictive is None:
            self._predictive = _predictive.PredictiveEngine(
                self.store, client=self._embedding_client)
        return self._predictive

    def _predictive_enabled(self, job):
        return _predictive.PredictiveEngine.enabled_for(job)

    def _predictive_for_job(self, job):
        """The predictive engine when this job opted in, else None."""
        return (self._predictive_engine()
                if self._predictive_enabled(job) else None)

    def _routing_router(self):
        """Router whose profiles predictive routing may choose
        among, or None for callable providers (no profile set
        to route between — prediction then stays inert)."""
        if isinstance(self.provider, _router.Router):
            return self.provider
        if self.provider is None:
            return _router.Router(store=self.store)
        return None

    def _task_findings(self, job_id):
        """Deterministic pre-step findings as a short string:
        workspace shape + missing capabilities, when recorded."""
        parts = []
        try:
            for event in self.store.list_events(job_id, limit=200):
                kind = event.get("kind")
                data = event.get("data") or {}
                if kind == "deterministic_pre_steps" and not parts:
                    parts.append("files %s; tests %s" % (
                        data.get("retrieved_files", "?"),
                        event.get("detail") or ""))
                if kind == "host_detected":
                    missing = (data.get("shown_missing")
                               or data.get("missing") or [])
                    if missing:
                        parts.append("missing capabilities: %s"
                                     % ", ".join(
                                         str(m) for m in missing[:6]))
        except Exception:
            pass
        return "; ".join(p for p in parts if p)[:400]

    def _backup_eligible(self, backup, profile, disclosure, job,
                         est_cost):
        """(eligible, reason) for a cloud backup pick, applying
        exactly the gates cloud routing uses today: escalation
        authorization, the privacy gate (disclosure +
        allow_private_data), and the cost budget."""
        if backup is None:
            return False, "no backup profile configured"
        if not getattr(profile, "allow_escalation", False):
            return False, "cloud escalation not authorized for this job"
        if not getattr(backup, "allow_escalation_target", True):
            return False, "backup profile is not an escalation target"
        if disclosure not in ("allow_private_external", "external_ok"):
            return False, ("privacy gate: disclosure policy %s does "
                           "not permit private data to leave the box"
                           % (disclosure or "local_only"))
        if not getattr(backup, "allow_private_data", False):
            return False, ("privacy gate: backup profile does not "
                           "allow private data")
        budgets = ((job or {}).get("config") or {}).get("budgets") or {}
        max_cost = budgets.get("max_cost")
        if max_cost is not None and est_cost is not None:
            status = self.store.budget_status(job["id"]) or {}
            used = (status.get("used") or {}).get("cost") or 0
            if float(used) + float(est_cost) > float(max_cost):
                return False, ("budget gate: estimated cost %.4f "
                               "exceeds remaining cost budget"
                               % float(est_cost))
        return True, "eligible"

    def _predictive_route(self, job_id, task, messages, profile,
                          disclosure):
        """Predictive routing decision for one task.

        Returns (task_role, routed_provider, wait_outcome,
        block_cloud). ``wait_outcome`` is a waiting_approval
        result dict when a backup proposal needs the operator;
        otherwise None. ``block_cloud`` keeps this task local
        after a denied/ineligible backup pick, so reactive
        escalation cannot silently override the operator's
        "proceed local" (or trip the privacy gate).
        Prediction advises routing only — the verifier still
        decides completion, and a cloud backup is never picked
        silently: it goes through the approval machinery.
        """
        job = self.store.get_job(job_id) or {}
        engine = self._predictive_engine()
        router = self._routing_router()
        if router is None:
            return None, "", None, False
        threshold = _predictive.PredictiveEngine.threshold_for(job)
        base_request = {"kind": "task", "failures": 0,
                        "complexity": "normal",
                        "allow_escalation":
                            bool(getattr(profile,
                                         "allow_escalation", False)),
                        "disclosure_policy": disclosure,
                        "job_id": job_id}
        try:
            worker_profile = router.select_detailed(
                dict(base_request, role="worker"))["profile"]
            reasoner_profile = router.select_detailed(
                dict(base_request, role="reasoner"))["profile"]
        except Exception:
            return None, "", None, False
        findings = self._task_findings(job_id)
        prediction = engine.predict(job.get("goal") or "", task,
                                    findings=findings)
        worker_model = getattr(worker_profile, "model", "") or ""
        reasoner_model = getattr(reasoner_profile, "model", "") or ""
        worker_p, worker_n = engine.estimate_for(prediction,
                                                 worker_model)
        reasoner_p, reasoner_n = engine.estimate_for(
            prediction, reasoner_model)
        distinct_local_reasoner = bool(
            reasoner_profile is not None
            and not getattr(reasoner_profile, "external", False)
            and reasoner_profile.name != worker_profile.name)
        backup = None
        if getattr(reasoner_profile, "external", False):
            backup = reasoner_profile
        else:
            for candidate in router.profiles:
                if (getattr(candidate, "external", False)
                        and getattr(candidate,
                                    "allow_escalation_target", True)
                        and candidate.serves_role("reasoner")):
                    backup = candidate
                    break
        # Estimated backup cost from neighbor token history.
        est_cost = None
        if backup is not None:
            totals = [n.get("tokens") for n in
                      prediction.get("neighbors") or []]
            totals = [t for t in totals if isinstance(t, (int, float))]
            total_est = (sum(totals) / len(totals)) if totals else 8800
            try:
                est_cost = backup.cost_for({
                    "prompt_tokens": int(total_est * 0.85),
                    "completion_tokens": int(total_est * 0.15)})
            except Exception:
                est_cost = None
        task_role = ("reasoner"
                     if (task.get("complexity") or "") == "high"
                     else "worker")
        routed_provider = ""
        decision = ""
        wait_outcome = None
        block_cloud = False
        if not prediction.get("confident") or worker_p is None:
            decision = "reactive_low_confidence"
        elif worker_p >= threshold:
            decision = "worker_predicted_ok"
        else:
            # Worker predicted weak with adequate evidence.
            if distinct_local_reasoner and (
                    reasoner_p is None or reasoner_p >= threshold):
                task_role = "reasoner"
                decision = ("route_reasoner" if reasoner_p is not None
                            else "route_reasoner_evidence_sparse")
            else:
                eligible, why = self._backup_eligible(
                    backup, profile, disclosure, job, est_cost)
                if backup is not None and eligible:
                    digest = hashlib.sha256(json.dumps({
                        "kind": "predictive_backup",
                        "task_id": task["id"],
                        "provider": backup.name,
                        "model": backup.model},
                        sort_keys=True).encode("utf-8")).hexdigest()
                    approval = self.store.find_approval(job_id, digest)
                    status = (approval or {}).get("status") or ""
                    if status == "used":
                        routed_provider = backup.name
                        task_role = "reasoner"
                        decision = "backup_approved"
                    elif status == "approved":
                        ok, _reason = self.store.consume_approval(
                            approval["id"], digest, job_id=job_id,
                            target=backup.name)
                        if ok:
                            routed_provider = backup.name
                            task_role = "reasoner"
                            decision = "backup_approved"
                        else:
                            status = "expired"
                    if status == "denied":
                        task_role = ("reasoner"
                                     if distinct_local_reasoner
                                     else "worker")
                        decision = "backup_denied"
                        block_cloud = True
                    elif not routed_provider:
                        if status != "pending":
                            approval = self.store.create_approval(
                                job_id, digest, tool="model_routing",
                                category="predictive_backup",
                                target=backup.name,
                                task_id=task["id"])
                            self.store.add_event(
                                job_id, "predictive_routing",
                                "backup %s (%s) proposed: %s" % (
                                    backup.name, backup.model,
                                    engine.evidence_text(
                                        prediction,
                                        [worker_model,
                                         reasoner_model])),
                                task_id=task["id"],
                                data={
                                    "phase": "backup_proposed",
                                    "approval_id": approval["id"],
                                    "backup_provider": backup.name,
                                    "backup_model": backup.model,
                                    "estimated_cost": est_cost,
                                    "worker_model": worker_model,
                                    "worker_p": worker_p,
                                    "reasoner_model": reasoner_model,
                                    "reasoner_p": reasoner_p,
                                    "threshold": threshold,
                                    "per_model":
                                        prediction.get("per_model"),
                                    "neighbors":
                                        prediction.get("neighbors"),
                                    "evidence": engine.evidence_text(
                                        prediction,
                                        [worker_model,
                                         reasoner_model])})
                        decision = "backup_proposed"
                        self.store.set_status(job_id,
                                              "waiting_approval")
                        self.store.update_task(
                            task["id"], status="waiting_approval")
                        wait_outcome = {
                            "status": "waiting_approval",
                            "messages": messages}
                else:
                    task_role = ("reasoner"
                                 if distinct_local_reasoner
                                 else "worker")
                    decision = "best_local_no_backup: %s" % why
                    block_cloud = True
        # Record (or update) the prediction for calibration.
        confidence = ("adequate"
                      if prediction.get("confident")
                      and worker_p is not None else "low")
        open_prediction = self.store.get_open_prediction(task["id"])
        if open_prediction:
            self.store.update_prediction_route(
                open_prediction["id"], routed_role=task_role,
                routed_provider=routed_provider, decision=decision)
            phase = "routing_decision"
        else:
            self.store.add_prediction(
                job_id, task["id"], model=worker_model,
                provider=worker_profile.name, p_success=worker_p,
                confidence=confidence,
                neighbors=prediction.get("neighbors"),
                per_model=prediction.get("per_model"),
                routed_role=task_role,
                routed_provider=routed_provider,
                decision=decision, threshold=threshold)
            phase = "prediction"
        self.store.add_event(
            job_id, "predictive_routing",
            "%s: worker %s p=%s; routed %s%s" % (
                decision, worker_model, worker_p, task_role,
                (" via " + routed_provider) if routed_provider else ""),
            task_id=task["id"],
            data={"phase": phase, "decision": decision,
                  "worker_model": worker_model, "worker_p": worker_p,
                  "worker_n": worker_n,
                  "reasoner_model": reasoner_model,
                  "reasoner_p": reasoner_p, "reasoner_n": reasoner_n,
                  "threshold": threshold,
                  "confident": bool(prediction.get("confident")),
                  "neighbor_count":
                      prediction.get("neighbor_count", 0),
                  "per_model": prediction.get("per_model"),
                  "neighbors": prediction.get("neighbors"),
                  "evidence": engine.evidence_text(
                      prediction, [worker_model, reasoner_model]),
                  "routed_role": task_role,
                  "routed_provider": routed_provider,
                  "block_cloud": block_cloud,
                  "server": prediction.get("server", "unknown")})
        return task_role, routed_provider, wait_outcome, block_cloud

    def _transport_failed(self, job_id, task_id):
        """True when the task died of provider transport errors.

        Retry-budget exhaustion means every provider call in
        the final stretch failed at transport (server down,
        connection reset, timeout): the model never got to
        act, so the outcome says nothing about model or task.
        Recording it as a failure caution / predictive outcome
        would teach the memory layer that the *task* failed
        when the *infrastructure* did. Terminal-state check:
        the job sits in budget_exhausted with the retries
        dimension recorded — a state only the provider-error
        retry path produces, and one a later resume replaces
        (status moves on), so a resumed-then-model-failed job
        is never misread as a transport death."""
        try:
            job = self.store.get_job(job_id) or {}
            return job.get("status") == "budget_exhausted" and \
                job.get("exhausted_dimension") == "retries"
        except Exception:
            return False

    def _record_outcome(self, job, task, outcome_status):
        """Index a terminal task outcome + resolve its
        prediction (predictive jobs only, fail-soft)."""
        if task.get("kind") or not self._predictive_enabled(job):
            return
        if outcome_status != "verified_complete" and \
                self._transport_failed(job["id"], task["id"]):
            # Infrastructure death, not a model outcome: leave
            # the prediction unresolved so calibration never
            # counts it against the estimator or the model.
            try:
                self.store.add_event(
                    job["id"], "learning_skipped_transport",
                    "outcome not recorded: provider transport "
                    "failure (retry budget exhausted)",
                    task_id=task["id"])
            except Exception:
                pass
            return
        try:
            engine = self._predictive_engine()
            model, provider, tokens = engine._task_model(
                job["id"], task["id"])
            success = outcome_status == "verified_complete"
            reason = "" if success else (
                job.get("error") or outcome_status)
            engine.record_outcome(
                job, task, success, model, provider=provider,
                reason=reason, tokens=tokens,
                findings=self._task_findings(job["id"]))
            self.store.resolve_prediction(
                task["id"], success, outcome_status=outcome_status)
        except Exception:
            pass

    # ---- job creation -------------------------------------------------
    def create_job(self, goal, project_path=None, criteria=None,
                   budgets=None, disclosure_policy="local_only",
                   parent_job_id="", depth=0, profile=None,
                   plan_with_provider=True,
                   budget_preset=DEFAULT_BUDGET_PRESET,
                   clarify=False, embedding_assist=None,
                   embedding_assist_top_k=None,
                   predictive_routing=None,
                   predictive_threshold=None, assisted_mode=None,
                   defer_prep=False):
        profile = profile or self.profile
        criteria = _verifier.normalize_criteria(criteria)
        preset_name, merged_budgets = resolve_budgets(budget_preset,
                                                      budgets)
        if embedding_assist is None:
            embedding_assist = _embeddings.env_default_enabled()
        if predictive_routing is None:
            predictive_routing = _predictive.env_default_enabled()
        if predictive_threshold is None:
            predictive_threshold = _predictive.DEFAULT_THRESHOLD
        if assisted_mode is None:
            assisted_mode = _assisted.env_default_enabled()
        config = {"budgets": merged_budgets,
                  "budget_preset": preset_name,
                  "preferred_provider": "",
                  "current_provider": "",
                  "disclosure_policy": disclosure_policy,
                  "profile": profile.to_dict(),
                  "isolation": _executor.isolation_label(),
                  "embedding_assist": bool(embedding_assist),
                  "embedding_assist_top_k":
                      int(embedding_assist_top_k
                          or _embeddings.DEFAULT_TOP_K),
                  "predictive_routing": bool(predictive_routing),
                  "predictive_threshold":
                      float(predictive_threshold),
                  "assisted_mode": bool(assisted_mode),
                  "prep_pending": bool(defer_prep),
                  "clarify": bool(clarify),
                  "plan_with_provider": bool(plan_with_provider)}
        job_id = self.store.create_job(
            goal, project_path=str(project_path or ""),
            parent_job_id=parent_job_id, depth=depth, config=config,
            criteria=criteria or [])
        if defer_prep:
            # Console submits: the synchronous contract (job
            # created, criteria normalized, budgets resolved)
            # holds, but filesystem prep (workspace copy/index/
            # pre-steps/plan) moves to the worker so submit
            # returns promptly with the job queued. The empty
            # workspace dir is created now (instant) so the
            # file browser shows a real empty workspace.
            workspace = os.path.join(
                self.store.workspaces_dir, job_id, "workspace")
            os.makedirs(workspace, exist_ok=True)
            self.store.update_job(job_id, workspace=workspace)
            if clarify:
                # Ambiguity assessment is deterministic and
                # cheap; questions are asked synchronously so
                # the submit response can show them. Excerpts
                # are empty (workspace not prepped yet); wording
                # still comes from the provider when available.
                ambiguous, reasons = _conversation.assess_ambiguity(
                    goal, criteria)
                if ambiguous:
                    questions, source = \
                        _conversation.clarification_questions(
                            self, job_id, goal, criteria, "",
                            profile, disclosure_policy)
                    self.store.set_clarification(job_id, {
                        "status": "asked", "questions": questions,
                        "reasons": reasons, "source": source,
                        "asked_at": time.time(), "answers": {},
                        "plan_with_provider":
                            bool(plan_with_provider)})
                    self.store.add_event(
                        job_id, "clarification_asked",
                        "; ".join(q["text"] for q in questions)[:500],
                        data={"questions": questions,
                              "source": source,
                              "reasons": reasons})
                    self.store.set_status(
                        job_id, "waiting_clarification")
            return job_id
        self._prepare_and_plan(job_id)
        return job_id

    def _set_prep_pending(self, job_id, value):
        job = self.store.get_job(job_id)
        config = dict((job or {}).get("config") or {})
        config["prep_pending"] = bool(value)
        self.store.update_job(job_id, config=config)

    @staticmethod
    def _amended_goal(job, record):
        """Objective with clarification answers folded in."""
        answers = (record or {}).get("answers") or {}
        lines = []
        for question in (record or {}).get("questions") or []:
            qid = question.get("id")
            if qid in answers:
                lines.append("- Q: %s\n  A: %s" % (
                    question.get("text"), answers[qid]))
        goal = job["goal"]
        if lines:
            goal = goal + "\n\nOperator clarifications:\n" + \
                "\n".join(lines)
        return goal

    def _prepare_and_plan(self, job_id):
        """Workspace prep + index + pre-steps + plan.

        Runs synchronously at create for direct callers, or in
        the worker before execution for deferred console
        submits. Idempotent across crash retries: prep reuses
        an existing worktree/copy target, the code index is
        rebuilt, and planning is skipped when tasks already
        exist. Returns "waiting" when clarification questions
        were asked, else "planned".
        """
        prep_started = time.time()
        job = self.store.get_job(job_id)
        config = job["config"] or {}
        profile = _policy.CapabilityProfile.from_dict(
            config.get("profile") or {})
        disclosure = config.get("disclosure_policy") or "local_only"
        goal = job["goal"]
        criteria = job.get("criteria") or []
        plan_with_provider = bool(
            config.get("plan_with_provider", True))
        workspace, _method = _executor.prepare_workspace(
            self.store, job_id, job.get("project_path"))
        self.store.update_job(job_id, workspace=workspace)
        # Deterministic pre-steps: index + retrieval before any model call.
        _context.build_code_index(self.store, job_id, workspace)
        if config.get("embedding_assist"):
            # Embedding assist: semantic code chunks + procedure
            # backfill. Fail-soft inside the engine; a down
            # embedding server simply leaves assist inert.
            try:
                assist = self._assist_engine()
                chunks = assist.index_code_chunks(job_id, workspace)
                filled = assist.backfill()
                self.store.add_event(
                    job_id, "embedding_assist_index",
                    "code chunks %d; backfill %s" % (chunks, filled),
                    data={"code_chunks": chunks, "backfill": filled,
                          "server": assist.client.state()})
            except Exception:
                pass
        if config.get("predictive_routing"):
            # Predictive routing: index verified outcomes from
            # existing jobs so the estimator starts warm where
            # history exists. Fail-soft; sparse history simply
            # yields low-confidence (reactive) routing.
            try:
                engine = self._predictive_engine()
                filled = engine.backfill_outcomes()
                self.store.add_event(
                    job_id, "predictive_index",
                    "outcome backfill %s" % (filled,),
                    data={"backfill": filled,
                          "server": engine.client.state()})
            except Exception:
                pass
        pre = _context.deterministic_pre_steps(self.store, job_id,
                                               workspace, goal)
        self.store.add_event(job_id, "deterministic_pre_steps",
                             "%d files, %d tests" % (pre["file_count"],
                                                     len(pre["test_files"])),
                             data={"retrieved_bytes": pre["retrieval"]["retrieved_bytes"],
                                   "retrieved_files": pre["retrieval"]["retrieved_files"],
                                   "prep_seconds": round(
                                       time.time() - prep_started, 3)})
        record = self.store.get_clarification(job_id)
        if record and record.get("status") in ("answered", "skipped"):
            if record.get("status") == "answered":
                goal = self._amended_goal(job, record)
            plan_with_provider = bool(
                record.get("plan_with_provider", plan_with_provider))
        elif config.get("clarify") and not record:
            ambiguous, reasons = _conversation.assess_ambiguity(
                goal, criteria)
            if ambiguous:
                questions, source = \
                    _conversation.clarification_questions(
                        self, job_id, goal, criteria,
                        _context.format_excerpts(pre["retrieval"]),
                        profile, disclosure)
                self.store.set_clarification(job_id, {
                    "status": "asked", "questions": questions,
                    "reasons": reasons, "source": source,
                    "asked_at": time.time(), "answers": {},
                    "plan_with_provider": bool(plan_with_provider)})
                self.store.add_event(
                    job_id, "clarification_asked",
                    "; ".join(q["text"] for q in questions)[:500],
                    data={"questions": questions, "source": source,
                          "reasons": reasons})
                self.store.set_status(job_id, "waiting_clarification")
                # Prep is done; the answer path finalizes the
                # plan against the prepped workspace.
                self._set_prep_pending(job_id, False)
                return "waiting"
        if not self.store.list_tasks(job_id):
            self._finalize_plan(job_id, goal, criteria, profile,
                                disclosure, pre, plan_with_provider)
        self._set_prep_pending(job_id, False)
        return "planned"

    def _finalize_plan(self, job_id, goal, criteria, profile,
                       disclosure_policy, pre, plan_with_provider):
        """Plan the task graph and seed the conversation.

        Runs at creation, or after clarification answers fold into
        the objective. Deterministic prerequisites are guaranteed
        by the planner on both paths.
        """
        job = self.store.get_job(job_id)
        workspace = job["workspace"]
        guidance = _context.load_project_guidance(
            workspace, job.get("project_path"))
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
            # Planner-invented criteria with unknown types can
            # never pass verification (the verifier fails them
            # by construction), permanently blocking the task.
            # Keep only known criterion types; a task left with
            # none inherits the job criteria.
            task_criteria = [
                c for c in _verifier.normalize_criteria(task["criteria"])
                if c.get("type") in _verifier.CRITERION_TYPES]
            self.store.create_task(
                job_id, task["title"], description=task["description"],
                depends_on=[id_map[d] for d in task["depends_on"]
                            if d in id_map],
                criteria=task_criteria or criteria or [],
                complexity=task["complexity"], task_id=id_map[task["id"]],
                kind=task.get("kind") or "",
                capability=task.get("capability") or "")
        excerpt_text = _context.format_excerpts(pre["retrieval"])
        user_content = "Objective: %s" % goal
        if excerpt_text:
            user_content += "\n\nTargeted retrieved excerpts:\n" + excerpt_text
        messages = [{"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}]
        self.store.update_job(job_id, messages=messages)

    def _clarification_context(self, job_id):
        job = self.store.get_job(job_id)
        config = job["config"] or {}
        profile = _policy.CapabilityProfile.from_dict(
            config.get("profile") or {})
        disclosure = config.get("disclosure_policy") or "local_only"
        pre = _context.deterministic_pre_steps(
            self.store, job_id, job["workspace"], job["goal"])
        record = self.store.get_clarification(job_id)
        return job, profile, disclosure, pre, record


    def _record_answers(self, job_id, job, record, answers):
        """Persist clarification answers + merged criteria.

        Shared by the immediate path (plan finalized here) and
        the deferred-prep path (worker finalizes after prep).
        Returns (clean_answers, criteria).
        """
        questions = record.get("questions") or []
        clean = {}
        for question in questions:
            qid = question.get("id")
            text = str(answers.get(qid) or "").strip()[:2000]
            if text:
                clean[qid] = text
        criteria = list(job.get("criteria") or [])
        existing = {json.dumps(c, sort_keys=True, default=str)
                    for c in criteria}
        for criterion in _conversation.criteria_from_answers(clean):
            key = json.dumps(criterion, sort_keys=True, default=str)
            if key not in existing:
                criteria.append(criterion)
                existing.add(key)
        self.store.update_job(job_id, criteria=criteria)
        record = dict(record)
        record["status"] = "answered"
        record["answers"] = clean
        record["answered_at"] = time.time()
        self.store.set_clarification(job_id, record)
        self.store.add_event(
            job_id, "clarification_answered",
            "; ".join("%s: %s" % (k, v[:120])
                      for k, v in clean.items())[:500],
            data={"answers": clean})
        return clean, criteria

    def answer_clarification(self, job_id, answers):
        """Fold operator answers into the plan and criteria.

        Answers amend the objective the planner sees; explicit
        criterion syntax in answers (file:path, command:...,
        receipt) merges into the job's acceptance criteria. The
        job then queues for execution.
        """
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        if job["status"] != "waiting_clarification":
            return {"ok": False,
                    "error": "job is not waiting for clarification"}
        if not isinstance(answers, dict):
            return {"ok": False, "error": "answers must be an object"}
        if (job.get("config") or {}).get("prep_pending"):
            # Deferred prep: record the answers and queue; the
            # worker preps the workspace and finalizes the plan
            # (with the amended objective) before executing.
            record = self.store.get_clarification(job_id) or {}
            clean, criteria = self._record_answers(
                job_id, job, record, answers)
            self.store.set_status(job_id, "queued")
            return {"ok": True, "job_id": job_id, "status": "queued",
                    "answers": clean, "criteria": criteria}
        job, profile, disclosure, pre, record = \
            self._clarification_context(job_id)
        clean, criteria = self._record_answers(
            job_id, job, record, answers)
        goal = self._amended_goal(job, dict(
            record, answers=clean))
        self._finalize_plan(
            job_id, goal, criteria, profile, disclosure, pre,
            bool(record.get("plan_with_provider", True)))
        self.store.set_status(job_id, "queued")
        return {"ok": True, "job_id": job_id, "status": "queued",
                "answers": clean, "criteria": criteria}

    def skip_clarification(self, job_id):
        """Proceed without answers; the original objective stands."""
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        if job["status"] != "waiting_clarification":
            return {"ok": False,
                    "error": "job is not waiting for clarification"}
        if (job.get("config") or {}).get("prep_pending"):
            # Deferred prep: queue now; the worker preps and
            # plans with the original objective.
            record = dict(self.store.get_clarification(job_id) or {})
            record["status"] = "skipped"
            record["answered_at"] = time.time()
            self.store.set_clarification(job_id, record)
            self.store.add_event(job_id, "clarification_skipped",
                                 "operator chose to proceed")
            self.store.set_status(job_id, "queued")
            return {"ok": True, "job_id": job_id, "status": "queued"}
        job, profile, disclosure, pre, record = \
            self._clarification_context(job_id)
        record = dict(record)
        record["status"] = "skipped"
        record["answered_at"] = time.time()
        self.store.set_clarification(job_id, record)
        self.store.add_event(job_id, "clarification_skipped",
                             "operator chose to proceed")
        self._finalize_plan(
            job_id, job["goal"], job.get("criteria") or [], profile,
            disclosure, pre,
            bool(record.get("plan_with_provider", True)))
        self.store.set_status(job_id, "queued")
        return {"ok": True, "job_id": job_id, "status": "queued"}

    # ---- provider plumbing ---------------------------------------------
    def _current_provider_for(self, job_id):
        current = self._current_provider.get(job_id)
        if current:
            return current
        job = self.store.get_job(job_id)
        current = ((job or {}).get("config") or {}).get(
            "current_provider") or ""
        if current:
            self._current_provider[job_id] = current
        return current

    def _context_budget(self, job_id, task, task_role, signals,
                        failures):
        """Estimated-token budget for context assembly.

        The serving window must hold the messages AND the tool
        schemas AND the output reservation. Budgeting messages
        alone (the old fixed 8000) let an 8192-token local model
        receive a prompt it rejected, burning retries on server
        400s. With a real Router, budget from the selected
        profile's context limit; callable test providers keep
        the historical default."""
        if self.provider is not None and not isinstance(
                self.provider, _router.Router):
            return 8000
        router = self.provider if isinstance(
            self.provider, _router.Router) else _router.Router(
                store=self.store)
        job = self.store.get_job(job_id)
        config = (job or {}).get("config") or {}
        provisional = {
            "role": task_role,
            "escalation_signals": dict(signals),
            "failures": failures,
            "complexity": task.get("complexity") or "normal",
            "current_provider": self._current_provider_for(job_id),
            "preferred_provider": config.get("preferred_provider") or "",
            # Conservative: assume private data so selection (and
            # therefore the budget) reflects the local profile
            # whenever the privacy gate would apply.
            "has_private_data": True,
            "allow_escalation": True,
        }
        limit = router.context_limit_for(provisional) or 8192
        schema_tokens = int(_context.estimate_tokens(
            _tools.tool_schemas()) * 1.2)
        budget = limit - schema_tokens - 1024 - 512
        return max(1200, budget)

    def _call_provider(self, request, job_id, profile, disclosure_policy,
                       telemetry=None, task_id=""):
        telemetry = telemetry or {}
        request = dict(request)
        request.setdefault("job_id", job_id)
        request.setdefault("disclosure_policy", disclosure_policy)
        request.setdefault("allow_escalation", profile.allow_escalation)
        request.setdefault("context_tokens_est",
                           telemetry.get("context_tokens_est"))
        job = self.store.get_job(job_id)
        config = (job or {}).get("config") or {}
        if not request.get("preferred_provider"):
            request["preferred_provider"] = config.get(
                "preferred_provider") or ""
        previous_provider = self._current_provider_for(job_id)
        request.setdefault("current_provider", previous_provider)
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
        result = self._apply_content_tool_parsing(result, request)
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
            task_id=task_id,
            ttft_s=result.get("ttft_s"),
            prompt_ms=result.get("prompt_ms"),
            prompt_per_second=result.get("prompt_per_second"),
            role=result.get("role", ""),
            tool_call_source=result.get("tool_call_source", ""),
            switched_from=result.get("switched_from") or "")
        job = self.store.get_job(job_id)
        agg = dict(job["usage"] or {})
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(key), int):
                agg[key] = agg.get(key, 0) + usage[key]
        self.store.update_job(job_id, usage=agg)
        # Mid-mission switch bookkeeping: a provider change is an
        # event (receipt-visible via the event stream) and the
        # persisted current provider; messages, task state, and
        # memory are untouched, so identity carries over.
        new_provider = result.get("provider") or ""
        if new_provider and previous_provider and \
                new_provider != previous_provider:
            self.store.add_event(
                job_id, "model_switch",
                "%s -> %s" % (previous_provider, new_provider),
                task_id=task_id,
                data={"from": previous_provider, "to": new_provider,
                      "model": result.get("model", ""),
                      "role": result.get("role", ""),
                      "reason": result.get("routing_reason", ""),
                      "escalation_reason":
                          result.get("escalation_reason", "")})
        if new_provider:
            self._current_provider[job_id] = new_provider
            self.store.set_current_provider(job_id, new_provider)
        return result

    def _apply_content_tool_parsing(self, result, request):
        """Content tool-call fallback for non-Router providers.

        Router.complete already parses; callable/legacy providers
        get the same treatment here so every path handles models
        that emit tool calls as content. Structured tool_calls
        stay authoritative and are never re-parsed.
        """
        if not isinstance(result, dict):
            return result
        message = result.get("message") or {}
        if result.get("tool_call_source"):
            return result
        if message.get("tool_calls"):
            result["tool_call_source"] = "structured"
            result.setdefault("tool_parse_failures", 0)
            return result
        result["tool_call_source"] = "none"
        result.setdefault("tool_parse_failures", 0)
        if not request.get("tools"):
            return result
        calls, cleaned, failures = _router.parse_content_tool_calls(
            message.get("content"),
            _router.tool_names_from_request(request))
        if calls:
            message = dict(message)
            message["tool_calls"] = calls
            message["content"] = cleaned or None
            result["message"] = message
            result["tool_call_source"] = "content_parsed"
        elif failures:
            message = dict(message)
            message["content"] = cleaned or None
            result["message"] = message
        result["tool_parse_failures"] = failures
        return result

    # ---- assisted mode ---------------------------------------------------
    def _assisted_state(self, job, task):
        workspace = job.get("workspace") or ""
        objective = "%s. %s %s" % (job.get("goal") or "",
                                   task.get("title") or "",
                                   task.get("description") or "")
        return {
            "repair_attempts": 0,
            "claim_attempts": 0,
            "finish_directives": 0,
            "finish_only_pending": False,
            "degenerate_streak": 0,
            "context_resets": 0,
            "grammar_relaxed": False,
            "tool_only_pending": False,
            "verify_fail_streak": 0,
            "stagnation": 0,
            "seen_hashes": set(),
            "prev_signature": None,
            "last_checked": None,
            "recovery_done": set(),
            "grammar_announced": False,
            "repair_context": {
                "named_files": [p for p in _assisted.named_paths(
                    objective, workspace)
                    if os.path.isfile(os.path.join(workspace, p))],
                "search_term": _assisted._search_term(objective)},
            "objective": objective,
        }

    def _assisted_group(self, job_id, task, calls, messages, profile,
                        step, label, data):
        """Execute deterministic assisted steps via the tool group.

        Returns (outcome, messages); outcome is the tool-group
        result. Steps are journaled and receipted like any tool
        execution, labelled deterministic (0 model tokens).
        """
        self.store.add_event(
            job_id, "assisted_deterministic_step", label,
            task_id=task["id"],
            data=dict(data or {}, step=step,
                      tools=[(c.get("function") or {}).get("name")
                             for c in calls]))
        messages.append({"role": "assistant", "content": None,
                         "tool_calls": calls})
        self.store.update_job(job_id, messages=messages)
        outcome = self._execute_tool_group(
            job_id, task, calls, messages, profile, step,
            {"provider": "assisted-deterministic", "model": ""})
        return outcome, outcome["messages"]

    def _assisted_terminal(self, job_id, task, outcome, messages, step):
        """Map a deterministic-group outcome to a task return, or None."""
        status = outcome.get("status")
        if status == "interrupted":
            self._settle_interrupt(job_id, phase="tool_execution",
                                   task_id=task["id"], step=step,
                                   messages=messages)
            return {"status": "paused", "messages": messages}
        if status == "waiting_approval":
            self.store.set_status(job_id, "waiting_approval")
            self.store.update_task(task["id"],
                                   status="waiting_approval")
            return {"status": "waiting_approval", "messages": messages}
        if status == "cancelled":
            return {"status": "cancelled", "messages": messages}
        if status == "budget_exhausted":
            return self._exhaust_budget(
                job_id, task["id"], step, messages,
                outcome.get("dimension") or "tool_executions")
        return None

    def _assisted_router_steps(self, job_id, task, messages, profile,
                               a_state):
        """Deterministic first steps for mechanical objectives.

        Returns a terminal task outcome or None to continue into
        the model loop.
        """
        job = self.store.get_job(job_id)
        workspace = job.get("workspace") or ""
        classification = _assisted.classify_objective(
            a_state["objective"], workspace, task.get("criteria"))
        if not classification:
            return None
        step = 0
        outcome, messages = self._assisted_group(
            job_id, task, classification["steps"], messages, profile,
            step, "%s: %s" % (classification["kind"],
                              classification["rationale"]),
            {"kind": classification["kind"],
             "rationale": classification["rationale"]})
        terminal = self._assisted_terminal(
            job_id, task, outcome, messages, step)
        if terminal is not None:
            terminal["messages"] = messages
            return terminal
        for _round in range(2):
            evidence = _assisted.evidence_entries(
                self.store, job_id, task["id"])
            followups = _assisted.followup_steps(
                classification, evidence, text=a_state["objective"],
                workspace=workspace)
            if not followups:
                break
            outcome, messages = self._assisted_group(
                job_id, task, followups, messages, profile, step,
                "%s followup" % classification["kind"],
                {"kind": classification["kind"], "followup": True})
            terminal = self._assisted_terminal(
                job_id, task, outcome, messages, step)
            if terminal is not None:
                terminal["messages"] = messages
                return terminal
        # A named-file read that missed triggers list-the-parent.
        recovered = self._assisted_recovery(
            job_id, task, messages, profile, step, a_state,
            journal_before=0)
        if recovered is not None:
            return recovered
        return None

    def _assisted_recovery(self, job_id, task, messages, profile,
                           step, a_state, journal_before):
        """Read-miss -> list parent dir (once per path)."""
        journal = self.store.journal_list(job_id)
        for row in journal[journal_before:]:
            if row.get("task_id") not in (task["id"], None, ""):
                continue
            try:
                result = json.loads(row.get("result_json") or "{}")
                args = json.loads(row.get("args_json") or "{}")
            except Exception:
                continue
            call = _assisted.recovery_step(
                row.get("tool") or "", args, result,
                a_state["recovery_done"])
            if call is None:
                continue
            path = (args or {}).get("path") or ""
            a_state["recovery_done"].add(path)
            outcome, messages = self._assisted_group(
                job_id, task, [call], messages, profile, step,
                "recovery: %s missed; listing parent" % path,
                {"kind": "recovery", "missed_path": path})
            self.store.add_event(
                job_id, "assisted_recovery",
                "read miss on %s; listed parent" % path,
                task_id=task["id"], data={"path": path})
            terminal = self._assisted_terminal(
                job_id, task, outcome, messages, step)
            if terminal is not None:
                terminal["messages"] = messages
                return terminal
        return None

    def _assisted_early_exit(self, job_id, task, messages, a_state,
                             step):
        """Finish (or direct a finish) when criteria are satisfied.

        Returns a terminal outcome, or None to continue. Force-
        finish applies only when no text criteria remain: the
        independent verifier has passed everything, so the task
        is complete regardless of model prose. Text criteria
        require the model to state the grounded values, so the
        model gets a finish directive instead.
        """
        job = self.store.get_job(job_id)
        workspace = job.get("workspace") or ""
        signature = _assisted.workspace_signature(workspace)
        evidence = _assisted.evidence_entries(
            self.store, job_id, task["id"])
        check_key = (signature, len(evidence))
        if check_key == a_state["last_checked"]:
            return None
        journal = self.store.journal_list(job_id)
        maybe, _pending = _assisted.cheap_criteria_state(
            self.store, job_id, workspace, task.get("criteria"),
            evidence, journal)
        a_state["last_checked"] = check_key
        if not maybe:
            return None
        _assisted.ground_text_criteria(
            self.store, job_id, task["id"], task.get("criteria"),
            evidence)
        outcome = _verifier.verify_criteria(
            self.store, job_id, workspace, task.get("criteria"),
            task_id=task["id"], claim_text="",
            data_dir=self.data_dir)
        self.store.add_event(
            job_id, "verification",
            "verified" if outcome["verified"] else outcome["reason"],
            task_id=task["id"],
            data={"phase": "assisted_early_exit"})
        if not outcome["verified"]:
            return None
        details = "; ".join(
            "%s: %s" % ((r.get("criterion") or {}).get("type") or "?",
                        r.get("detail") or "")
            for r in outcome.get("results") or [])
        if not _assisted.text_criteria(task.get("criteria")):
            claim = "Verified complete. %s" % details[:1000]
            self.store.add_claim(job_id, claim, task_id=task["id"])
            self.store.update_job(job_id, report=claim,
                                  messages=messages)
            self.store.update_task(task["id"],
                                   status="verified_complete",
                                   result=claim)
            self.store.add_event(
                job_id, "assisted_early_exit",
                "criteria verified; finished without further "
                "model calls", task_id=task["id"],
                data={"mode": "force_finish", "step": step})
            job_now = self.store.get_job(job_id)
            self._record_procedure(job_now, task)
            self._checkpoint(job_id, task["id"], step, messages)
            return {"status": "verified_complete", "messages": messages}
        if a_state["finish_directives"] >= \
                _assisted.MAX_FINISH_DIRECTIVES:
            # The verifier passed everything; only the model's
            # prose is missing. Compose the finish from the
            # grounding evidence instead of discarding a
            # verified completion.
            finished = self._assisted_evidence_finish(
                job_id, task, messages, step, outcome,
                evidence, "finish directives exhausted")
            if finished is not None:
                return finished
            self.store.add_event(
                job_id, "assisted_early_exit",
                "criteria evidence-satisfied but the model did "
                "not state the answer after %d directives"
                % a_state["finish_directives"],
                task_id=task["id"], data={"mode": "reported"})
            self.store.update_task(task["id"], status="reported",
                                   result="criteria evidence-"
                                          "satisfied; answer not "
                                          "stated by model")
            self._checkpoint(job_id, task["id"], step, messages)
            return {"status": "reported", "messages": messages}
        a_state["finish_directives"] += 1
        a_state["finish_only_pending"] = True
        messages.append({"role": "user", "content":
                         "[criteria met] Independent verification "
                         "confirms the acceptance criteria are "
                         "satisfied by the gathered evidence. "
                         "Finish now: state the outcome and the "
                         "key values from the evidence in one or "
                         "two sentences. Do not call more tools. "
                         "Reply with exactly one JSON object: "
                         "{\"finish\": \"<summary>\"}."})
        self.store.add_event(
            job_id, "assisted_early_exit",
            "criteria verified; finish directive %d"
            % a_state["finish_directives"], task_id=task["id"],
            data={"mode": "directive", "step": step})
        self.store.update_job(job_id, messages=messages)
        return None

    def _assisted_evidence_finish(self, job_id, task, messages,
                                  step, outcome=None, evidence=None,
                                  reason=""):
        """Finish from verified evidence when prose cannot land.

        Re-verifies (or reuses a fresh verification) and, only
        when every criterion passes, composes the final answer
        from the grounding tool-result lines. Returns a terminal
        outcome, or None when criteria do not verify or a text
        criterion has no grounding evidence line — in which
        case nothing is claimed.
        """
        job = self.store.get_job(job_id)
        workspace = job.get("workspace") or ""
        if evidence is None:
            evidence = _assisted.evidence_entries(
                self.store, job_id, task["id"])
        _assisted.ground_text_criteria(
            self.store, job_id, task["id"], task.get("criteria"),
            evidence)
        if outcome is None:
            outcome = _verifier.verify_criteria(
                self.store, job_id, workspace,
                task.get("criteria"), task_id=task["id"],
                claim_text="", data_dir=self.data_dir)
        if not outcome.get("verified"):
            return None
        claim = _assisted.compose_grounded_finish(
            task.get("criteria"), evidence,
            outcome.get("results"))
        if not claim:
            return None
        self.store.add_claim(job_id, claim, task_id=task["id"])
        self.store.update_job(job_id, report=claim,
                              messages=messages)
        self.store.update_task(task["id"],
                               status="verified_complete",
                               result=claim)
        self.store.add_event(
            job_id, "assisted_early_exit",
            "criteria verified; finish composed from evidence "
            "(%s)" % (reason or "model finish unavailable"),
            task_id=task["id"],
            data={"mode": "evidence_finish", "step": step})
        job_now = self.store.get_job(job_id)
        self._record_procedure(job_now, task)
        self._checkpoint(job_id, task["id"], step, messages)
        return {"status": "verified_complete",
                "messages": messages}

    def _assisted_progress_guard(self, job_id, task, messages,
                                 a_state, step, tool_outcome):
        """Stagnation directive/escalation; terminal outcome or None."""
        job = self.store.get_job(job_id)
        signature = _assisted.workspace_signature(
            job.get("workspace") or "")
        result_hash = tool_outcome.get("result_hash") or ""
        new_info = bool(result_hash) and \
            result_hash not in a_state["seen_hashes"]
        a_state["seen_hashes"].add(result_hash)
        progress = signature != a_state["prev_signature"] or new_info
        a_state["prev_signature"] = signature
        if progress:
            a_state["stagnation"] = 0
            return None
        a_state["stagnation"] += 1
        if a_state["stagnation"] in (
                _assisted.STAGNATION_DIRECTIVE_AT,
                _assisted.STAGNATION_PAUSE_AT - 1):
            evidence = _assisted.evidence_entries(
                self.store, job_id, task["id"])
            hints = _assisted.unmet_criteria_hints(
                self.store, job_id, job.get("workspace") or "",
                task["criteria"], evidence,
                self.store.journal_list(job_id))
            hint_text = (" Unmet criteria: %s." % "; ".join(hints)
                         if hints else "")
            messages.append({"role": "user", "content":
                             "[no progress] The last steps changed "
                             "nothing in the workspace and added no "
                             "new evidence.%s Take a state-changing "
                             "action toward an unmet criterion "
                             "(write, edit, or run something), not "
                             "another read or list; or finish if "
                             "the criteria are met." % hint_text})
            self.store.add_event(
                job_id, "assisted_progress_guard",
                "stagnation directive at step %d" % step,
                task_id=task["id"],
                data={"stagnation": a_state["stagnation"],
                      "hints": hints})
            self.store.update_job(job_id, messages=messages)
            a_state["stagnation_escalated"] = True
            return None
        if a_state["stagnation"] >= _assisted.STAGNATION_PAUSE_AT:
            self.store.add_event(
                job_id, "assisted_progress_guard",
                "paused: no progress after %d sterile groups"
                % a_state["stagnation"], task_id=task["id"],
                data={"stagnation": a_state["stagnation"]})
            self.store.set_status(
                job_id, "paused",
                error="assisted progress guard: no progress")
            self.store.update_task(task["id"], status="paused")
            return {"status": "paused", "messages": messages}
        return None

    def _assisted_turn(self, job_id, task, result, messages, step,
                       a_state, tool_schemas):
        """Assisted processing of one provider turn.

        Mutates result["message"] (calls installed, content
        cleaned) and returns the action: "calls" (execute),
        "reprompt" (feedback appended; loop again), "exhausted"
        (repairs spent; standard failure accounting), or
        "finish" (claim path).
        """
        message = dict(result.get("message") or {})
        content = message.get("content")
        calls = list(message.get("tool_calls") or [])
        presented = {}
        for schema in tool_schemas or []:
            fn = (schema or {}).get("function") or {}
            spec = _tools.get_spec(fn.get("name") or "")
            if spec is not None:
                presented[spec.name] = spec
        if result.get("grammar_applied") \
                and not a_state["grammar_announced"]:
            a_state["grammar_announced"] = True
            self.store.add_event(
                job_id, "assisted_grammar",
                "grammar-constrained tool calls active",
                task_id=task["id"],
                data={"applied": True,
                      "fallback": bool(result.get("grammar_fallback"))})
        elif result.get("grammar_fallback"):
            self.store.add_event(
                job_id, "assisted_grammar",
                "grammar rejected by provider; unconstrained "
                "fallback with repair layer", task_id=task["id"],
                data={"applied": False, "fallback": True})
        from_content = False
        if not calls:
            env_calls, finish_text = _assisted.parse_envelope(content)
            if env_calls:
                calls = env_calls
                from_content = True
            elif finish_text is not None and not finish_text.strip():
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "Your finish summary was empty. Reply with "
                    "exactly one JSON object: {\"finish\": "
                    "\"<one or two sentences stating the outcome "
                    "and the key values from the evidence>\"}.",
                    "degenerate_turn")
            elif finish_text is not None:
                cleaned, stripped = _assisted.clean_finish_text(
                    finish_text)
                if stripped:
                    self.store.add_event(
                        job_id, "assisted_repair",
                        "stripped harness marker from finish "
                        "summary", task_id=task["id"],
                        data={"kind": "marker_strip",
                              "tool": "finish"})
                message["content"] = cleaned
                message.pop("tool_calls", None)
                a_state["degenerate_streak"] = 0
                result["message"] = message
                return "finish"
            else:
                extracted, notes = _assisted.extract_calls_lenient(
                    content, list(presented.values()))
                if extracted:
                    calls = extracted
                    from_content = True
                    self.store.add_event(
                        job_id, "assisted_repair",
                        "extracted %d call(s) from imperfect "
                        "content" % len(calls), task_id=task["id"],
                        data={"kind": "extraction", "notes": notes})
        if not calls:
            if _assisted.is_degenerate_turn(content):
                a_state["degenerate_streak"] = \
                    a_state.get("degenerate_streak", 0) + 1
                if a_state["degenerate_streak"] >= 2 \
                        and not a_state.get("grammar_relaxed") \
                        and not a_state.get("finish_only_pending"):
                    # Grammar turns collapsed to empty output
                    # repeatedly: relax the grammar for the
                    # next turn and let the repair layer
                    # validate native tool calls instead.
                    a_state["grammar_relaxed"] = True
                    self.store.add_event(
                        job_id, "assisted_repair",
                        "grammar relaxed after %d degenerate "
                        "turns; next turn unconstrained"
                        % a_state["degenerate_streak"],
                        task_id=task["id"],
                        data={"kind": "grammar_relaxed"})
                    return self._assisted_reprompt(
                        job_id, task, messages, a_state,
                        "Your last response was empty. Reply "
                        "with tool calls for offered tools, or "
                        "a short summary if the task is "
                        "complete.",
                        "degenerate_turn")
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "Your last response was empty. Reply with "
                    "exactly one JSON object: {\"calls\": "
                    "[{\"tool\": \"<name>\", \"arguments\": "
                    "{...}}]} for an offered tool, or "
                    "{\"finish\": \"<summary>\"}.",
                    "degenerate_turn")
            parse_failures = int(result.get("tool_parse_failures") or 0)
            if parse_failures > 0:
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "Your last message contained an invalid tool "
                    "call (%d parse failure(s)). Emit exactly one "
                    "JSON object: {\"calls\": [{\"tool\": \"<name>\", "
                    "\"arguments\": {...}}]} for an offered tool, "
                    "or {\"finish\": \"<summary>\"}. Offered tools: %s."
                    % (parse_failures,
                       ", ".join(sorted(presented)) or "none"),
                    "parse_failure")
            if _assisted.looks_like_narrated_intent(content):
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "You described an action but emitted no tool "
                    "call. Emit the tool call now as "
                    "{\"calls\": [{\"tool\": \"<name>\", "
                    "\"arguments\": {...}}]}.",
                    "narrated_intent")
            cleaned, stripped = _assisted.clean_finish_text(content)
            if stripped:
                self.store.add_event(
                    job_id, "assisted_repair",
                    "stripped harness marker from finish summary",
                    task_id=task["id"],
                    data={"kind": "marker_strip", "tool": "finish"})
                message["content"] = cleaned
                result["message"] = message
            return "finish"
        # Repair pass over the calls.
        repaired_calls = []
        for call in calls:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            spec = presented.get(name)
            if spec is None:
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "Tool %r is not available this turn. Offered "
                    "tools: %s. Emit a call for an offered tool."
                    % (name, ", ".join(sorted(presented)) or "none"),
                    "unknown_tool")
            raw_args = fn.get("arguments")
            try:
                args = json.loads(raw_args or "{}", strict=False)
            except Exception:
                args = None
            if not isinstance(args, dict):
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "Arguments for %s were not a JSON object. Emit "
                    "{\"tool\": \"%s\", \"arguments\": {...}} with "
                    "arguments matching this schema: %s"
                    % (name, name, json.dumps(spec.schema())),
                    "args_not_object")
            # Marker stripping runs even on schema-valid args: a
            # leaked harness marker inside a string is valid JSON
            # and valid schema, but it is format corruption, not
            # content (grammar fixes structure, not string bodies).
            args, marker_notes = _assisted.strip_arg_markers(args)
            if marker_notes:
                self.store.add_event(
                    job_id, "assisted_repair",
                    "%s: %s" % (name, "; ".join(marker_notes)),
                    task_id=task["id"],
                    data={"kind": "marker_strip", "tool": name,
                          "repairs": marker_notes})
                call = {"id": call.get("id")
                        or ("assist-" + uuid.uuid4().hex[:12]),
                        "type": "function",
                        "function": {"name": name,
                                     "arguments": json.dumps(args)}}
            error = _assisted.validate_call(spec, args)
            if error is None:
                repaired_calls.append(call)
                continue
            fixed, repairs_or_error = _assisted.repair_args(
                spec, args, a_state["repair_context"])
            if fixed is None:
                return self._assisted_reprompt(
                    job_id, task, messages, a_state,
                    "Invalid arguments for %s: %s. Emit a corrected "
                    "call matching this schema: %s"
                    % (name, repairs_or_error,
                       json.dumps(spec.schema())),
                    "invalid_args")
            self.store.add_event(
                job_id, "assisted_repair",
                "%s: %s" % (name, "; ".join(repairs_or_error)),
                task_id=task["id"],
                data={"kind": "arg_repair", "tool": name,
                      "repairs": repairs_or_error})
            repaired_calls.append({
                "id": call.get("id") or ("assist-" + uuid.uuid4().hex[:12]),
                "type": "function",
                "function": {"name": name,
                             "arguments": json.dumps(fixed)}})
        if len(repaired_calls) > MAX_TOOL_CALLS_PER_TURN:
            # Over-cap call groups are a format excess, not a
            # terminal failure: keep the first calls, journal
            # the truncation; the model can re-issue the rest.
            dropped = len(repaired_calls) - MAX_TOOL_CALLS_PER_TURN
            repaired_calls = repaired_calls[:MAX_TOOL_CALLS_PER_TURN]
            self.store.add_event(
                job_id, "assisted_repair",
                "truncated %d excess tool call(s) beyond the "
                "per-turn cap" % dropped, task_id=task["id"],
                data={"kind": "calls_truncated",
                      "dropped": dropped})
        message["tool_calls"] = repaired_calls
        if from_content:
            # The calls were recovered from content; the raw
            # envelope/narration would only pollute history.
            message["content"] = None
        # A productive turn ends the degenerate streak. The
        # grammar relaxation latches for the rest of the task:
        # a model that collapsed under grammar on this task
        # shape will collapse again, and each collapse costs
        # two degenerate generations. Directed finish turns
        # still use the finish grammar.
        a_state["degenerate_streak"] = 0
        a_state["tool_only_pending"] = False
        a_state["verify_fail_streak"] = 0
        result["message"] = message
        return "calls"

    def _assisted_reprompt(self, job_id, task, messages, a_state,
                           feedback, kind):
        a_state["repair_attempts"] += 1
        self.store.add_event(
            job_id, "assisted_repair",
            "re-prompt (%s, attempt %d): %s" % (
                kind, a_state["repair_attempts"], feedback[:200]),
            task_id=task["id"],
            data={"kind": "reprompt", "reason": kind,
                  "attempt": a_state["repair_attempts"]})
        if a_state["repair_attempts"] > _assisted.MAX_REPAIRS_PER_STEP:
            # Repair burn is invisible to the progress guard (it
            # only sees executed tool groups), and a job retry
            # replays the same polluted context shape. One
            # compact-context reset per task: discard the
            # degenerate turns, keep the objective, the unmet
            # criteria, and the gathered evidence, and let the
            # model start aimed. A second exhaustion fails
            # honestly as before.
            if a_state.get("context_resets", 0) < \
                    _assisted.MAX_CONTEXT_RESETS_PER_TASK:
                return self._assisted_context_reset(
                    job_id, task, messages, a_state, kind)
            return "exhausted"
        messages.append({"role": "user",
                         "content": "[assisted repair] %s" % feedback})
        self.store.update_job(job_id, messages=messages)
        return "reprompt"

    def _assisted_context_reset(self, job_id, task, messages,
                                a_state, kind):
        job = self.store.get_job(job_id)
        workspace = job.get("workspace") or ""
        evidence = _assisted.evidence_entries(
            self.store, job_id, task["id"])
        journal = self.store.journal_list(job_id)
        _maybe, pending = _assisted.cheap_criteria_state(
            self.store, job_id, workspace, task.get("criteria"),
            evidence, journal)
        digest = _assisted.reset_digest(
            a_state.get("objective") or job.get("goal") or "",
            task.get("criteria"), pending, evidence)
        fresh = []
        if messages and (messages[0] or {}).get("role") == "system":
            fresh.append(messages[0])
        fresh.append({"role": "user", "content":
                      "[context reset] Your previous turns made "
                      "no progress and were discarded. Start "
                      "from this verified state:\n%s\nTake one "
                      "action now that changes state toward the "
                      "unmet criteria, or finish if they are "
                      "met. Reply with exactly one JSON object: "
                      "{\"calls\": [{\"tool\": \"<name>\", "
                      "\"arguments\": {...}}]} for an offered "
                      "tool, or {\"finish\": \"<summary>\"}."
                      % digest})
        messages[:] = fresh
        a_state["context_resets"] = \
            a_state.get("context_resets", 0) + 1
        a_state["repair_attempts"] = 0
        a_state["degenerate_streak"] = 0
        self.store.add_event(
            job_id, "assisted_recovery",
            "context reset %d after repair exhaustion (%s); "
            "%d unmet criteria, %d evidence lines carried"
            % (a_state["context_resets"], kind,
               len(pending), len(evidence)),
            task_id=task["id"],
            data={"kind": "context_reset",
                  "reason": kind,
                  "resets": a_state["context_resets"],
                  "pending": len(pending)})
        self.store.update_job(job_id, messages=messages)
        return "reprompt"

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
        if job and job["status"] in ("paused", "interrupted",
                                     "waiting_approval",
                                     "budget_exhausted"):
            # Budget counters persist across resume; a job resumed
            # without authorize_more simply exhausts again at the
            # same dimension, honestly.
            self.store.set_status(job_id, "queued")
            return self.run_job(job_id)
        return job

    def switch_model(self, job_id, provider_name):
        """Operator-forced provider switch for subsequent calls.

        Persists the preferred provider on the job; the next
        provider call honors it without restarting the task
        (messages and task state carry over). An empty name
        clears the preference back to automatic routing. The
        switch is recorded as a model_switch event.
        """
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        provider_name = str(provider_name or "")
        if provider_name and isinstance(self.provider, _router.Router):
            known = [p.name for p in self.provider.profiles]
            if provider_name not in known:
                return {"ok": False,
                        "error": "unknown provider: %s" % provider_name,
                        "known_providers": known}
        previous = self._current_provider_for(job_id)
        self.store.set_preferred_provider(job_id, provider_name)
        self.store.add_event(
            job_id, "model_switch",
            "operator switch to %s" % (provider_name or "automatic routing"),
            data={"from": previous, "to": provider_name,
                  "reason": "operator-forced switch"})
        return {"ok": True, "job_id": job_id, "from": previous,
                "to": provider_name}

    def authorize_more(self, job_id, extra):
        """Raise persisted budget limits (operator action).

        ``extra`` maps dimensions or budget keys to amounts to
        add (e.g. {"calls": 20}). Counters are never reset; the
        job resumes against the raised limits. Returns the new
        budget_status.
        """
        job = self.store.get_job(job_id)
        if job is None:
            return None
        return self.store.add_budget(job_id, extra)

    def budget_status(self, job_id):
        return self.store.budget_status(job_id)

    def model_review(self, job_id, task_id=""):
        """Advisory model review of a job's current claim.

        Uses the ``review`` request kind (reasoner-profile model).
        The review is recorded as an event and returned, but it
        can never mark work verified: only the deterministic
        verifier (verify_job / verify_criteria) produces
        verified_complete. A review consumes budget like any
        other provider call.
        """
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        config = job["config"] or {}
        profile = _policy.CapabilityProfile.from_dict(
            config.get("profile") or {})
        disclosure = config.get("disclosure_policy") or "local_only"
        dimension = self._budget_dimension(job)
        if dimension:
            return {"ok": False, "error": "budget_exhausted",
                    "dimension": dimension}
        task = None
        if task_id:
            task = self.store.get_task(task_id)
        criteria = (task or {}).get("criteria") or job.get("criteria") or []
        prompt = (
            "Review the following claim against the acceptance "
            "criteria. This review is advisory only; deterministic "
            "verification decides completion. Reply with a short "
            "assessment of gaps or risks.\n\nClaim:\n%s\n\n"
            "Criteria:\n%s" % (
                (job.get("report") or "")[:4000],
                json.dumps(criteria, default=str)[:2000]))
        request = {"messages": [{"role": "user", "content": prompt}],
                   "max_tokens": 1024, "temperature": 0.0,
                   "kind": "review", "role": "verifier",
                   "complexity": "high", "failures": 0}
        self.store.update_job(job_id, calls=int(job.get("calls") or 0) + 1)
        try:
            result = self._call_provider(request, job_id, profile,
                                         disclosure, task_id=task_id)
        except _router.PrivacyBlocked as e:
            return {"ok": False, "error": str(e)}
        review_text = (result.get("message") or {}).get("content") or ""
        self.store.add_event(
            job_id, "model_review", review_text[:500], task_id=task_id,
            data={"provider": result.get("provider", ""),
                  "model": result.get("model", ""),
                  "advisory_only": True})
        return {"ok": True, "review": review_text,
                "provider": result.get("provider", ""),
                "model": result.get("model", ""),
                "advisory_only": True, "verified": False}

    def delegate_to_worker(self, job_id, task_id, objective,
                           backend_name="mya-agent", max_calls=12):
        """Delegate a bounded sub-task to a worker backend.

        The worker (e.g. the hosted Mya agent) executes under
        console policy, budgets, and receipts; its summary is a
        claim recorded as an event — completion still requires
        the deterministic verifier. Usage flows through
        _call_provider so mission budget accounting stays exact.
        """
        from . import worker_backends as _workers
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        backend = _workers.get_backend(backend_name)
        if backend is None:
            return {"ok": False,
                    "error": "unknown worker backend: %s" % backend_name}
        dimension = self._budget_dimension(job)
        if dimension:
            return {"ok": False, "error": "budget_exhausted",
                    "dimension": dimension}
        config = job["config"] or {}
        profile = _policy.CapabilityProfile.from_dict(
            config.get("profile") or {})
        disclosure = config.get("disclosure_policy") or "local_only"
        budgets = config.get("budgets") or {}
        remaining = max(0, int(budgets.get("max_calls") or 0)
                        - int(job.get("calls") or 0))
        slice_calls = max(1, min(int(max_calls or 12), remaining or 1))
        workspace = job["workspace"]
        runtime = self

        class _RouterAdapter:
            def complete(self, messages=None, tools=None, kind="chat",
                         role="worker", disclosure_policy="local_only",
                         allow_escalation=False):
                request = {"messages": messages or [],
                           "max_tokens": 1024, "temperature": 0.3,
                           "kind": kind, "role": role,
                           "tools": tools}
                result = runtime._call_provider(
                    request, job_id, profile, disclosure,
                    task_id=task_id)
                usage = result.get("usage") or {}
                return {
                    "content": (result.get("message") or {}).get(
                        "content") or "",
                    "prompt_tokens": usage.get("prompt_tokens") or 0,
                    "completion_tokens":
                        usage.get("completion_tokens") or 0}

        action_counter = [0]

        def on_action(action):
            action_counter[0] += 1
            idem = "%s:%s:worker:%d" % (job_id, task_id,
                                        action_counter[0])
            try:
                _receipts.issue_receipt(
                    self.store, self.data_dir, job_id, idem,
                    tool="worker:%s" % action.get("tool"),
                    task_id=task_id, step=action_counter[0],
                    provider=backend_name, model=backend_name,
                    policy_decision={
                        "category": "execute_workspace",
                        "allowed": not action.get("denied"),
                        "reason": "worker backend action under "
                                  "console policy"},
                    exit_status="ok" if action.get("ok") else "error",
                    artifact_hashes=[],
                    detail=str(action.get("argv")
                               or action.get("args") or "")[:300])
            except Exception:
                self.store.add_event(job_id, "receipt_failed",
                                     "worker:%s" % action.get("tool"),
                                     task_id=task_id)
            self.store.add_event(
                job_id, "worker_action",
                "%s %s" % (action.get("tool"),
                           "ok" if action.get("ok") else "failed"),
                task_id=task_id,
                data={"tool": action.get("tool"),
                      "ok": bool(action.get("ok"))})

        spec = {"objective": objective, "workspace": workspace,
                "profile": profile,
                "budget_slice": {"max_calls": slice_calls},
                "router": _RouterAdapter(),
                "disclosure_policy": disclosure,
                "on_action": on_action}
        self.store.add_event(
            job_id, "worker_delegation_started", objective[:300],
            task_id=task_id,
            data={"backend": backend_name, "max_calls": slice_calls})
        result = backend.delegate(spec)
        self.store.update_job(
            job_id,
            calls=int(job.get("calls") or 0) + result.usage["calls"])
        self.store.add_event(
            job_id, "worker_delegation", result.summary[:500],
            task_id=task_id,
            data={"backend": backend_name, "status": result.status,
                  "calls": result.usage["calls"],
                  "advisory_only": True})
        out = result.to_dict()
        out["ok"] = result.status == "completed_claim"
        out["verified"] = False
        out["note"] = ("worker output is a claim; run verify_task "
                       "against the acceptance criteria")
        return out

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

    # ---- conversational layer -------------------------------------------
    def chat(self, job_id, message):
        """Answer an operator chat message about a job (grounded,
        cited, budget-counted). See hub.engineering.conversation."""
        return _conversation.chat(self, job_id, message)

    def confirm_steer(self, job_id, proposal_id, interrupt=False):
        return _conversation.confirm_proposal(
            self, job_id, proposal_id, interrupt=interrupt)

    def dismiss_steer(self, job_id, proposal_id):
        return _conversation.dismiss_proposal(
            self.store, job_id, proposal_id)

    def chat_history(self, job_id):
        return _conversation.chat_history(self.store, job_id)

    # ---- mid-step interrupt ----------------------------------------------
    def interrupt(self, job_id, redirect=""):
        """Operator mid-step interrupt.

        Records a durable interrupt request. When a live worker
        loop owns the job (fresh lease), the loop settles at the
        next check — step boundary, after the in-flight provider
        call returns (its turn is discarded before any tool runs),
        or mid-tool-execution via the cancel check. The bridge
        additionally terminates the worker process so an in-flight
        provider call is cancelled immediately, then calls
        settle_interrupt. When no live loop owns the job, the
        interrupt settles here. Either way the settle is the same:
        journal rows marked interrupted, checkpoint written, job
        paused (or left queued/waiting), receipt issued, redirect
        steering queued for resume. Budgets and the receipt chain
        stay intact; an interrupted step never consumes a retry.
        """
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        if job["status"] in ("cancelled", "verified_complete",
                             "reported", "failed",
                             "budget_exhausted"):
            return {"ok": False, "error": "job already finished"}
        record = self.store.request_interrupt(job_id, redirect)
        lease = self.store.get_lease(job_id) or {}
        expires = lease.get("expires_at")
        live = job["status"] in ("running", "cancelling") and \
            isinstance(expires, (int, float)) and expires > time.time()
        if live:
            return {"ok": True, "pending": True, "interrupt": record}
        return self._settle_interrupt(job_id, phase="operator_request")

    def settle_interrupt(self, job_id, phase="worker_terminated"):
        """Settle a pending interrupt (bridge path, after the
        worker process has been terminated)."""
        return self._settle_interrupt(job_id, phase=phase)

    def _settle_interrupt(self, job_id, phase="", task_id=None,
                          step=None, messages=None):
        job = self.store.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "job not found"}
        record = self.store.interrupt_record(job_id)
        if record.get("settled_at") and \
                not self.store.interrupt_requested(job_id):
            return {"ok": True, "already_settled": True,
                    "interrupt": record,
                    "status": job["status"]}
        if not record.get("requested_at"):
            record = self.store.request_interrupt(job_id, "")
        interrupted_rows = self.store.journal_interrupt(job_id)
        interrupted_tools = [r.get("tool") for r in interrupted_rows]
        tasks = self.store.list_tasks(job_id)
        running_task = next(
            (t for t in tasks if t.get("status") == "running"), None)
        settle_task_id = task_id or (
            running_task["id"] if running_task else "")
        if step is None:
            latest = self.store.latest_checkpoint(job_id)
            step = int((latest or {}).get("step") or 0)
        if messages is None:
            messages = list(job.get("messages") or [])
        try:
            self._checkpoint(job_id, settle_task_id, step, messages)
        except Exception:
            pass
        status = job["status"]
        if status in ("running", "cancelling", "queued"):
            # Queued pauses too: an interrupt is an explicit stop,
            # and a queued job left queued would be relaunched by
            # queue dispatch. Resume is the explicit restart; the
            # redirect steering applies then. waiting_approval /
            # waiting_clarification keep their state (the pending
            # operator decision is still the next action).
            self.store.set_status(job_id, "paused")
            status = "paused"
            if running_task:
                self.store.update_task(running_task["id"],
                                       status="paused")
        redirect = str(record.get("redirect") or "")
        try:
            _receipts.issue_receipt(
                self.store, self.data_dir, job_id,
                "%s:interrupt:%s" % (job_id, record.get("requested_at")),
                tool="operator_interrupt", task_id=settle_task_id,
                step=step, provider="", model="",
                policy_decision={"category": "operator",
                                 "allowed": True,
                                 "reason": "operator mid-step "
                                           "interrupt"},
                exit_status="interrupted",
                detail="phase=%s tools=%s redirect=%s" % (
                    phase, ",".join(interrupted_tools) or "none",
                    redirect[:200]))
        except Exception:
            self.store.add_event(job_id, "receipt_failed",
                                 "operator_interrupt",
                                 task_id=settle_task_id)
        self.store.add_event(
            job_id, "interrupted",
            "interrupted at %s; tools interrupted: %s" % (
                phase or "operator request",
                ", ".join(interrupted_tools) or "none"),
            task_id=settle_task_id,
            data={"phase": phase, "tools": interrupted_tools,
                  "redirect": bool(redirect)})
        if redirect:
            self.store.add_steering(job_id, redirect)
        settled = self.store.settle_interrupt(job_id, phase=phase)
        return {"ok": True, "interrupt": settled, "status": status,
                "tools_interrupted": interrupted_tools,
                "redirect_queued": bool(redirect)}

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
        max_workers = parent_budgets.get("max_concurrent_workers")
        if max_workers is not None:
            active = self.store.active_child_count(parent_job_id)
            if active >= int(max_workers):
                self.store.add_event(
                    parent_job_id, "delegation_denied",
                    "concurrent worker cap reached: %d/%d" % (
                        active, int(max_workers)),
                    data={"active_workers": active,
                          "max_concurrent_workers": int(max_workers),
                          "dimension": "concurrent_workers"})
                return {"ok": False,
                        "error": "concurrent worker cap reached",
                        "dimension": "concurrent_workers",
                        "active_workers": active,
                        "max_concurrent_workers": int(max_workers)}
        remaining_calls = max(0, int(parent_budgets.get("max_calls") or 0) - int(parent.get("calls") or 0))
        child_calls = remaining_calls if max_calls is None else min(int(max_calls), remaining_calls)
        child_budgets = dict(parent_budgets)
        child_budgets["max_calls"] = child_calls
        child_profile = parent_profile
        if requested_profile is not None:
            child_profile = parent_profile.intersect(requested_profile)
        parent_config = parent["config"] or {}
        child_id = self.create_job(
            goal, criteria=criteria or [], budgets=child_budgets,
            disclosure_policy=parent_config.get("disclosure_policy", "local_only"),
            parent_job_id=parent_job_id, depth=depth, profile=child_profile,
            plan_with_provider=False,
            embedding_assist=bool(parent_config.get("embedding_assist")),
            predictive_routing=bool(
                parent_config.get("predictive_routing")),
            assisted_mode=bool(parent_config.get("assisted_mode")),
            budget_preset=parent_config.get(
                "budget_preset") or DEFAULT_BUDGET_PRESET)
        # A bounded sub-task operates on the parent's workspace
        # files (read the manifest, write the summary). Delegation
        # is synchronous, so sharing the workspace has no
        # concurrent writers; repoint the child at the parent
        # workspace and rebuild its code index there. Without
        # this the child ran in an empty workspace and could
        # neither read parent files nor land writes the parent's
        # criteria can verify.
        parent_workspace = parent.get("workspace") or ""
        if parent_workspace:
            self.store.update_job(child_id, workspace=parent_workspace)
            try:
                _context.build_code_index(
                    self.store, child_id, parent_workspace)
            except Exception:
                pass
        self.store.add_event(parent_job_id, "delegated", goal[:300],
                             data={"child_job_id": child_id, "depth": depth,
                                   "max_calls": child_calls})
        result = {"ok": True, "child_job_id": child_id, "depth": depth,
                  "max_calls": child_calls,
                  "profile": child_profile.to_dict()}
        if run_child:
            child = self.run_job(child_id)
            result["child_status"] = child["status"] if child else "unknown"
            if parent_workspace:
                # The child may have written files the parent's
                # retrieval should now see.
                try:
                    _context.build_code_index(
                        self.store, parent_job_id, parent_workspace)
                except Exception:
                    pass
        return result

    # ---- memory -------------------------------------------------------------
    def _record_procedure(self, job, task):
        if task.get("kind"):
            # Setup steps are harness mechanics, not learned
            # workflows; procedures come from verified model work.
            return
        steps = []
        for row in self.store.journal_list(job["id"]):
            if row.get("task_id") == task["id"] and row.get("status") == "finished":
                steps.append({"tool": row["tool"],
                              "args_hash": row["args_hash"],
                              "result_hash": row["result_hash"]})
        evidence = [e["id"] for e in self.store.list_evidence(job["id"], task["id"])]
        procedure_id = self.store.add_procedure(
            task["title"], steps, job_id=job["id"],
            task_id=task["id"], evidence=evidence)
        self.store.add_task_memory(job["id"], "verified: %s" % task["title"],
                                   kind="procedure", task_id=task["id"],
                                   data={"steps": steps})
        if self._assist_enabled(job):
            # Embed the verified procedure so similar future
            # tasks retrieve it as guidance (fail-soft).
            try:
                self._assist_engine().record_procedure({
                    "id": procedure_id, "title": task["title"],
                    "steps": steps, "job_id": job["id"],
                    "task_id": task["id"]})
            except Exception:
                pass
        self._vector_memory_write(job, task)

    def _record_failure(self, job, task, reason):
        """Embed a failed trajectory as a caution (assist only).

        Mirrors _record_procedure: deterministic setup steps are
        harness mechanics, not model failures, and are skipped.
        """
        if task.get("kind") or not self._assist_enabled(job):
            return
        if self._transport_failed(job["id"], task["id"]):
            # The provider transport died; the model never
            # acted. A failure caution recorded here would
            # teach future tasks to fear this task shape for
            # an infrastructure reason.
            try:
                self.store.add_event(
                    job["id"], "learning_skipped_transport",
                    "failure not recorded: provider transport "
                    "failure (retry budget exhausted)",
                    task_id=task["id"])
            except Exception:
                pass
            return
        try:
            tools_seq = [
                r["tool"] for r in self.store.journal_list(job["id"])
                if r.get("task_id") == task["id"]]
            model = ""
            try:
                latest = self.store.latest_usage(job["id"]) or {}
                model = latest.get("model") or ""
            except Exception:
                pass
            self._assist_engine().record_failure_record(
                task.get("title") or "", str(reason or "failed")[:300],
                tools_seq, job_id=job["id"], task_id=task["id"],
                model=model)
        except Exception:
            pass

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
    def _budget_dimension(self, job):
        """First exhausted call-blocking dimension, or "".

        Uses persisted counters (store.budget_status): calls,
        input/output tokens (provider-reported; unknown usage
        never exhausts), cost (priced usage only), accumulated
        elapsed seconds, and tool executions.
        """
        status = self.store.budget_status(job["id"])
        if not status:
            return ""
        return status.get("exhausted_dimension") or ""

    def _budget_exceeded(self, job, started_at=None):
        """Backward-compatible message form of _budget_dimension."""
        dimension = self._budget_dimension(job)
        if not dimension:
            return ""
        return _BUDGET_MESSAGES.get(dimension,
                                    "%s budget exhausted" % dimension)

    def _exhaust_budget(self, job_id, task_id, step, messages, dimension):
        """Checkpoint, then pause as budget_exhausted with the
        dimension recorded. Counters persist; authorize_more +
        resume continues from exactly here."""
        if task_id and _assisted.enabled_for(
                self.store.get_job(job_id)):
            # The work may already be done: a verified
            # completion must not be discarded because the
            # budget ran out before the finish prose landed.
            task = self.store.get_task(task_id)
            if task is not None:
                finished = self._assisted_evidence_finish(
                    job_id, task, messages, step,
                    reason="%s budget exhausted" % dimension)
                if finished is not None:
                    return finished
        self._checkpoint(job_id, task_id, step, messages)
        message = _BUDGET_MESSAGES.get(
            dimension, "%s budget exhausted" % dimension)
        self.store.mark_budget_exhausted(job_id, dimension, message)
        if task_id:
            self.store.update_task(task_id, status="budget_exhausted")
        return {"status": "budget_exhausted", "messages": messages,
                "dimension": dimension}

    def _retry_budget_exhausted(self, job_id):
        """True when persisted retries have reached max_retries.

        Checked at retry decision points (not before fresh calls):
        a job that used its retries on earlier errors keeps its
        remaining call budget for work that needs no retry.
        """
        status = self.store.budget_status(job_id)
        if not status:
            return False
        limit = status["limits"].get("retries")
        used = status["used"].get("retries")
        return limit is not None and used is not None and used >= limit

    def run_job(self, job_id):
        job = self.store.get_job(job_id)
        if job is None:
            raise ValueError("job not found: %s" % job_id)
        if job["status"] in ("verified_complete", "cancelled"):
            return job
        if job["status"] == "reported":
            return job
        if job["status"] == "waiting_clarification":
            # The plan is not finalized until the operator answers
            # or skips; never run an unplanned job.
            return job
        if not self.store.acquire_lease(job_id, self.owner,
                                        ttl_s=self.lease_ttl_s):
            self.store.add_event(job_id, "lease_denied",
                                 "another worker holds the lease")
            return self.store.get_job(job_id)
        started_at = time.time()
        # Elapsed budget time accumulates across run segments and
        # restarts; the segment closes however this run ends.
        self.store.begin_runtime_segment(job_id)
        # A single provider call on slow local hardware can run
        # for many minutes; step-boundary heartbeats alone let
        # the lease lapse mid-call and the console reports
        # WORKER_EXITED for a live mission. A lightweight thread
        # keeps the lease fresh (liveness only — zero inference
        # tokens, as required).
        import threading as _threading
        stop_beat = _threading.Event()

        def _beat():
            while not stop_beat.wait(30):
                try:
                    self.store.heartbeat(job_id, self.owner,
                                         ttl_s=self.lease_ttl_s)
                except Exception:
                    pass

        beat_thread = _threading.Thread(target=_beat, daemon=True,
                                        name="ceti-heartbeat")
        beat_thread.start()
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
            stop_beat.set()
            self.store.end_runtime_segment(job_id)
            self.store.release_lease(job_id, self.owner)

    def _run_job_inner(self, job_id, started_at):
        job = self.store.get_job(job_id)
        config = job["config"] or {}
        profile = _policy.CapabilityProfile.from_dict(config.get("profile") or {})
        disclosure = config.get("disclosure_policy") or "local_only"
        if config.get("prep_pending"):
            # Deferred console submit: prep the workspace and
            # finalize the plan here, in the worker, before
            # executing. A prep failure leaves prep_pending set
            # (run_job marks the job interrupted), so a resume
            # retries prep instead of executing unprepped.
            try:
                outcome = self._prepare_and_plan(job_id)
            except Exception as e:
                self.store.add_event(
                    job_id, "workspace_prep_failed",
                    "%s: %s" % (type(e).__name__, str(e)[:200]))
                raise
            if outcome == "waiting":
                return self.store.get_job(job_id)
            job = self.store.get_job(job_id)
            config = job["config"] or {}
            profile = _policy.CapabilityProfile.from_dict(
                config.get("profile") or {})
            disclosure = config.get("disclosure_policy") \
                or "local_only"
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
            if self.store.interrupt_requested(job_id):
                # Interrupt during a deterministic step settles at
                # the task boundary (deterministic steps are short
                # harness mechanics; model steps interrupt mid-step).
                self._settle_interrupt(job_id, phase="task_boundary",
                                       task_id=task["id"],
                                       messages=messages)
                return self.store.get_job(job_id)
            outcome = self._run_task(job_id, task, messages, profile,
                                     disclosure, started_at)
            messages = outcome["messages"]
            if outcome["status"] == "verified_complete":
                self._record_outcome(
                    self.store.get_job(job_id) or {}, task,
                    "verified_complete")
                continue
            # Deterministic prerequisite tasks prepare the job;
            # a reported (unverified) prerequisite is recorded
            # below but does not by itself block a verified
            # mission outcome — mission criteria decide.
            if not task.get("kind"):
                all_verified = False
            if outcome["status"] in ("failed", "budget_exhausted",
                                     "reported"):
                job_now = self.store.get_job(job_id) or {}
                reason = (job_now.get("error")
                          or ("budget exhausted"
                              if outcome["status"] == "budget_exhausted"
                              else "reported without verification"))
                self._record_failure(job_now, task, reason)
                self._record_outcome(job_now, task, outcome["status"])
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

    # ---- deterministic prerequisite tasks ------------------------------
    def _job_tool_dirs(self, job_id):
        from . import capabilities as _capabilities
        return (_capabilities.job_path_dirs(self.store, job_id),
                _capabilities.job_tools_dir(self.store, job_id))

    def _ensure_capability_runtime(self, job_id, task, name, profile,
                                   workspace, step=0,
                                   operator_initiated=False):
        """Detect + install a capability with approval orchestration.

        Returns {"status": present|installed|needs_approval|failed,
        "detail": str, "approval": dict|None}. Workspace installs
        are autonomous; host installs go through the approval
        model and only run after a consumed approval.
        """
        from . import capabilities as _capabilities
        result = _capabilities.ensure_capability(
            self.store, job_id, workspace, name, profile=profile,
            fetcher=self.capability_fetcher, data_dir=self.data_dir,
            task_id=task["id"], step=step,
            cancel_check=lambda: (self.store.get_job(job_id) or {}).get(
                "status") == "cancelling")
        if result.get("ok"):
            return {"status": "installed" if result.get("installed")
                    else "present",
                    "detail": result.get("detail") or (
                        "%s %s" % (name, result.get("version") or "")),
                    "approval": None}
        if not result.get("needs_host_install"):
            return {"status": "failed",
                    "detail": result.get("error") or
                    "capability install failed",
                    "approval": None}
        cap = _capabilities.get(name)
        if cap is None or not _capabilities.host_recipe_available(cap):
            note = (cap.install.get("note") if cap else "") or \
                "no host install recipe for this platform"
            return {"status": "failed",
                    "detail": "%s is missing and cannot be installed "
                              "automatically: %s" % (name, note),
                    "approval": None}
        decision = _policy.authorize(
            "install_capability", {"capability": name, "scope": "host"},
            job_id, profile, store=self.store,
            isolation=_executor.isolation_label())
        if decision.allowed:
            installed = _capabilities.install_capability(
                self.store, job_id, workspace, name, scope="host",
                data_dir=self.data_dir, task_id=task["id"], step=step)
            if installed.get("ok"):
                return {"status": "installed",
                        "detail": installed.get("detail") or "",
                        "approval": None}
            return {"status": "failed",
                    "detail": installed.get("error") or
                    "host install failed",
                    "approval": None}
        if decision.needs_approval:
            approval = self.store.find_approval(job_id, decision.digest)
            if approval is None or approval["status"] not in (
                    "pending", "approved"):
                approval = self.store.create_approval(
                    job_id, decision.digest, tool="install_capability",
                    category=decision.category, target=decision.target,
                    task_id=task["id"])
            return {"status": "needs_approval",
                    "detail": "host install of %s requires operator "
                              "approval" % name,
                    "approval": approval}
        if operator_initiated and "operator denied" in decision.reason:
            # The operator explicitly re-requested this install
            # (console Host install / CLI): that act supersedes
            # the earlier denial with a fresh approval card.
            # Agent-initiated retries never reach here.
            approval = self.store.create_approval(
                job_id, decision.digest, tool="install_capability",
                category=decision.category, target=decision.target,
                task_id=task["id"])
            return {"status": "needs_approval",
                    "detail": "host install of %s requires operator "
                              "approval" % name,
                    "approval": approval}
        return {"status": "failed", "detail": decision.reason,
                "approval": None}

    def _deterministic_receipt(self, job_id, task, tool, ok, detail,
                               artifact_hashes=None):
        idem_key = "%s:%s:deterministic:%s" % (job_id, task["id"], tool)
        try:
            _receipts.issue_receipt(
                self.store, self.data_dir, job_id, idem_key, tool=tool,
                task_id=task["id"], step=0, provider="", model="",
                policy_decision={"category": "deterministic",
                                 "allowed": True,
                                 "reason": "harness prerequisite step"},
                exit_status="ok" if ok else "error",
                artifact_hashes=artifact_hashes or [],
                detail=str(detail)[:300])
        except Exception:
            self.store.add_event(job_id, "receipt_failed", tool,
                                 task_id=task["id"])

    def _run_deterministic_task(self, job_id, task, messages, profile):
        """Execute a harness prerequisite step without a model call.

        Detection/installation outcomes are written as artifacts,
        events, and signed receipts, then verified against the
        task criteria exactly like model work. A setup step that
        cannot complete (host install awaiting approval, download
        failure) pauses or fails honestly — never silently passes.
        """
        from . import capabilities as _capabilities
        task_id = task["id"]
        kind = task.get("kind") or ""
        job = self.store.get_job(job_id)
        workspace = job["workspace"]
        self.store.heartbeat(job_id, self.owner, ttl_s=self.lease_ttl_s)
        self.store.add_event(job_id, "deterministic_step", kind,
                             task_id=task_id)
        detail = ""
        ok = True
        nonfatal = False
        try:
            if kind == "detect_host":
                path_dirs, _td = self._job_tool_dirs(job_id)
                report = _capabilities.host_report(
                    workspace, path_dirs=path_dirs,
                    include_gpu=bool(getattr(
                        profile, "allow_host_diagnostics", False)))
                artifacts = os.path.join(workspace, "artifacts")
                os.makedirs(artifacts, exist_ok=True)
                with open(os.path.join(artifacts, "host-report.json"),
                          "w", encoding="utf-8") as f:
                    json.dump(report, f, indent=2, sort_keys=True)
                missing = [c["name"] for c in report["capabilities"]
                           if not c["present"]]
                # Embedding assist gates the missing-capability
                # context shown to the model to task-relevant
                # entries (a small WORKER fixates on provisioning
                # irrelevant missing tools). The full report
                # artifact and the planner's ensure steps are
                # unchanged.
                shown_missing = missing
                gated_out_caps = []
                if self._assist_enabled(job):
                    descriptions = {
                        c["name"]: c.get("description") or ""
                        for c in report["capabilities"]}
                    gated = self._assist_engine().gate_capabilities(
                        job.get("goal") or "", missing, descriptions)
                    if gated is not None:
                        shown_missing, gated_out_caps = gated
                detail = ("host detected: %s %s; capabilities present "
                          "%d/%d; missing: %s" % (
                              report["platform"], report["machine"],
                              len(report["capabilities"]) - len(missing),
                              len(report["capabilities"]),
                              ", ".join(shown_missing) or "none"))
                self.store.add_event(job_id, "host_detected", detail,
                                     task_id=task_id,
                                     data={"report": report,
                                           "capabilities_gated_out":
                                               gated_out_caps})
            elif kind == "ensure_capability":
                name = task.get("capability") or ""
                result = self._ensure_capability_runtime(
                    job_id, task, name, profile, workspace, step=0)
                detail = result.get("detail") or result.get("status") or ""
                if result["status"] == "needs_approval":
                    approval = result.get("approval") or {}
                    self.store.add_event(
                        job_id, "approval_required", "install_capability",
                        task_id=task_id,
                        data={"approval_id": approval.get("id"),
                              "category": "host_privileged",
                              "capability": name})
                    self.store.set_status(job_id, "waiting_approval")
                    self.store.update_task(task_id,
                                           status="waiting_approval")
                    return {"status": "waiting_approval",
                            "messages": messages}
                ok = result["status"] in ("present", "installed")
                if not ok:
                    # A capability that cannot be provisioned
                    # (host installs disabled by policy, no
                    # recipe, download failure) degrades the
                    # job's toolset; it does not end the
                    # mission. Prerequisites prepare — mission
                    # criteria decide. The task reports
                    # unverified below, tools needing the
                    # capability fail specifically if used, and
                    # the outcome stays visible in the record.
                    nonfatal = True
                    self.store.add_event(
                        job_id, "capability_unavailable",
                        "%s: %s" % (name, detail), task_id=task_id,
                        data={"capability": name})
            elif kind == "detect_tablet":
                path_dirs, _td = self._job_tool_dirs(job_id)
                state = _capabilities.detect("adb", workspace=workspace,
                                             path_dirs=path_dirs)
                detection = {"adb_present": state["present"],
                             "adb_version": state.get("version") or "",
                             "devices": [], "checked_at": time.time()}
                if state["present"]:
                    res = _executor.run_argv(
                        [state["path"], "devices", "-l"], workspace,
                        timeout=30, path_dirs=path_dirs)
                    for line in (res.get("stdout") or "").splitlines():
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] in (
                                "device", "unauthorized", "offline"):
                            detection["devices"].append(
                                {"serial": parts[0], "state": parts[1]})
                    detection["raw"] = (res.get("stdout") or "")[:2000]
                else:
                    detection["error"] = "adb is not available"
                artifacts = os.path.join(workspace, "artifacts")
                os.makedirs(artifacts, exist_ok=True)
                with open(os.path.join(artifacts, "tablet-detection.json"),
                          "w", encoding="utf-8") as f:
                    json.dump(detection, f, indent=2, sort_keys=True)
                detail = ("adb %s; devices attached: %d" % (
                    "present" if state["present"] else "missing",
                    len(detection["devices"])))
                self.store.add_event(job_id, "tablet_detected", detail,
                                     task_id=task_id,
                                     data={"detection": detection})
            elif kind == "adb_audit":
                path_dirs, _td = self._job_tool_dirs(job_id)
                state = _capabilities.detect("adb", workspace=workspace,
                                             path_dirs=path_dirs)
                lines = ["# ADB hardware audit (read-only)", ""]
                devices = []
                if state["present"]:
                    lines.append("ADB: %s (%s)" % (state.get("version"),
                                                   state["path"]))
                    res = _executor.run_argv(
                        [state["path"], "devices", "-l"], workspace,
                        timeout=30, path_dirs=path_dirs)
                    for line in (res.get("stdout") or "").splitlines():
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == "device":
                            devices.append(parts[0])
                    lines.append("Devices: %s" % (", ".join(devices)
                                                  or "none attached"))
                else:
                    lines.append("ADB is not available on this host.")
                if devices:
                    serial = devices[0]
                    props = [
                        ("ro.product.model", "Model"),
                        ("ro.build.display.id", "Build"),
                        ("ro.build.version.release", "Android"),
                        ("ro.product.cpu.abi", "CPU ABI"),
                        ("ro.hardware", "Hardware"),
                    ]
                    for prop, label in props:
                        res = _executor.run_argv(
                            [state["path"], "-s", serial, "shell",
                             "getprop", prop], workspace, timeout=30,
                            path_dirs=path_dirs)
                        lines.append("- %s: %s" % (
                            label, (res.get("stdout") or "").strip()
                            or "unknown"))
                    for cmd, label in ((["shell", "cat", "/proc/cpuinfo"],
                                        "CPU"), (["shell", "cat",
                                                  "/proc/meminfo"],
                                                 "Memory")):
                        res = _executor.run_argv(
                            [state["path"], "-s", serial] + cmd, workspace,
                            timeout=30, path_dirs=path_dirs)
                        lines.append("")
                        lines.append("## %s" % label)
                        lines.append("```")
                        lines.append((res.get("stdout") or "")[:4000])
                        lines.append("```")
                    detail = "read-only audit complete for %s" % serial
                else:
                    lines.append("")
                    lines.append("No tablet is attached, so no hardware "
                                 "facts could be verified. Physical "
                                 "steps still needed: connect the "
                                 "tablet by USB with USB debugging "
                                 "enabled, accept the host key on the "
                                 "tablet, then re-run this mission.")
                    detail = ("no device attached; audit recorded the "
                              "absence and the physical steps needed")
                artifacts = os.path.join(workspace, "artifacts")
                os.makedirs(artifacts, exist_ok=True)
                with open(os.path.join(artifacts, "adb-audit.md"),
                          "w", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
                self.store.add_event(job_id, "adb_audit", detail,
                                     task_id=task_id)
            else:
                ok = False
                detail = "unknown deterministic task kind: %s" % kind
        except Exception as e:
            ok = False
            detail = "%s: %s" % (type(e).__name__, e)
        self._deterministic_receipt(job_id, task, kind, ok, detail)
        if not ok and not nonfatal:
            self.store.update_task(task_id, status="failed", result=detail)
            self.store.set_status(job_id, "failed", error=detail)
            return {"status": "failed", "messages": messages}
        outcome = _verifier.verify_criteria(
            self.store, job_id, workspace, task["criteria"],
            task_id=task_id, claim_text=detail, data_dir=self.data_dir)
        self.store.add_event(
            job_id, "verification",
            "verified" if outcome["verified"] else outcome["reason"],
            task_id=task_id)
        if outcome["verified"]:
            self.store.update_task(task_id, status="verified_complete",
                                   result=detail)
            messages.append({"role": "user", "content":
                             "[harness step] %s: %s" % (task["title"],
                                                        detail)})
            self.store.update_job(job_id, messages=messages)
            return {"status": "verified_complete", "messages": messages}
        self.store.update_task(task_id, status="reported", result=detail)
        return {"status": "reported", "messages": messages}

    def _run_task(self, job_id, task, messages, profile, disclosure,
                  started_at):
        task_id = task["id"]
        self.store.update_task(task_id, status="running")
        if task.get("kind"):
            return self._run_deterministic_task(job_id, task, messages,
                                                profile)
        budgets = ((self.store.get_job(job_id)["config"] or {}).get("budgets")
                   or DEFAULT_BUDGETS)
        max_retries = int(budgets.get("max_retries") or 0)
        failures = 0
        retries = 0
        loading_waits = 0
        transport_waits = 0
        transport_wait_total = 0
        step = 0
        loop_counts = {}
        loop_corrections = 0
        last_result_hash = ""
        # Adaptive routing state for this task: starts on the
        # worker role (reasoner for declared high complexity) and
        # latches to reasoner once escalation signals trip, so
        # the next provider call switches models mid-task without
        # losing messages or task state.
        signals = {"tool_parse_failures": 0, "loop_detected": False,
                   "compile_failures": 0, "capability_missing": False,
                   "context_overflow": False}
        overflow_compactions = 0
        verify_attempts = 0
        task_role = "reasoner" if (task.get("complexity") or "") == "high" \
            else "worker"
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
            if outcome["status"] == "interrupted":
                self._settle_interrupt(job_id, phase="tool_execution",
                                       task_id=task_id, step=1,
                                       messages=messages)
                return {"status": "paused", "messages": messages}
            if outcome["status"] == "waiting_approval":
                self.store.set_status(job_id, "waiting_approval")
                self.store.update_task(task_id, status="waiting_approval")
                return {"status": "waiting_approval", "messages": messages}
            if outcome["status"] == "budget_exhausted":
                return self._exhaust_budget(
                    job_id, task_id, step, messages,
                    outcome.get("dimension") or "tool_executions")
            self.store.update_job(job_id, pending=[], messages=messages)
            step = 1
        # Embedding assist (flag-controlled, fail-soft): verified
        # examples + failure caution retrieved once per task;
        # tool gating + semantic retrieval apply per step below.
        # With the flag off (or the embedding server down) every
        # value here stays at today's behavior.
        assist = self._assist_for_job(self.store.get_job(job_id))
        assist_guidance = ""
        assist_meta = {}
        assist_top_k = _embeddings.DEFAULT_TOP_K
        assist_last_presented = None
        if assist is not None:
            job_now = self.store.get_job(job_id)
            assist_top_k = _embeddings.AssistEngine.top_k_for(job_now)
            objective_text = "%s. %s %s" % (
                job_now.get("goal") or "", task.get("title") or "",
                task.get("description") or "")
            assist_guidance, assist_meta = assist.retrieve_guidance(
                objective_text)
            self.store.add_event(
                job_id, "embedding_assist",
                "examples %d; caution %s; server %s" % (
                    assist_meta.get("examples", 0),
                    bool(assist_meta.get("caution")),
                    assist_meta.get("server", "unknown")),
                task_id=task_id,
                data={"phase": "task_start",
                      "examples": assist_meta.get("examples", 0),
                      "example_sims":
                          assist_meta.get("example_sims", []),
                      "caution": bool(assist_meta.get("caution")),
                      "server": assist_meta.get("server", "unknown"),
                      "top_k": assist_top_k})
        # Predictive routing (flag-controlled, fail-soft): a
        # retrieval-based success estimate may route this task
        # to the reasoner before budget burns on a likely worker
        # failure, or propose a cloud backup through the
        # approval machinery. Low confidence = today's reactive
        # routing, unchanged. Prediction never decides
        # completion; the verifier does.
        routed_provider = ""
        predictive_block_cloud = False
        if self._predictive_for_job(
                self.store.get_job(job_id)) is not None:
            try:
                p_role, routed_provider, wait_outcome, \
                    predictive_block_cloud = \
                    self._predictive_route(
                        job_id, task, messages, profile, disclosure)
            except Exception as exc:
                # Fail-soft, but never silent: a broken predictor
                # must be visible in the job record.
                p_role, routed_provider, wait_outcome = None, "", None
                predictive_block_cloud = False
                try:
                    self.store.add_event(
                        job_id, "predictive_routing",
                        "predictive routing error: %s: %s" % (
                            type(exc).__name__, str(exc)[:200]),
                        task_id=task_id,
                        data={"phase": "error",
                              "error": type(exc).__name__})
                except Exception:
                    pass
            if wait_outcome is not None:
                return wait_outcome
            if p_role:
                task_role = p_role
        # Assisted mode (flag-controlled): deterministic first
        # steps for mechanical objectives run before the first
        # model turn; grammar/repair/early-exit/progress-guard
        # apply inside the loop. Flag off = today's behavior.
        assisted = _assisted.enabled_for(self.store.get_job(job_id))
        a_state = None
        if assisted:
            a_state = self._assisted_state(
                self.store.get_job(job_id), task)
            routed = self._assisted_router_steps(
                job_id, task, messages, profile, a_state)
            if routed is not None:
                return routed
            early = self._assisted_early_exit(
                job_id, task, messages, a_state, step)
            if early is not None:
                return early
        while True:
            job = self.store.get_job(job_id)
            if job["status"] == "cancelling":
                self.store.set_status(job_id, "cancelled")
                self.store.update_task(task_id, status="cancelled")
                return {"status": "cancelled", "messages": messages}
            if job["status"] == "paused":
                self.store.update_task(task_id, status="paused")
                return {"status": "paused", "messages": messages}
            if self.store.interrupt_requested(job_id):
                self._settle_interrupt(job_id, phase="step_boundary",
                                       task_id=task_id, step=step,
                                       messages=messages)
                return {"status": "paused", "messages": messages}
            self.store.heartbeat(job_id, self.owner, ttl_s=self.lease_ttl_s)
            # Steering applies at step boundaries only.
            for steer_msg in self.store.pop_steering(job_id):
                messages.append({"role": "user",
                                 "content": "[operator steering] %s" % steer_msg})
                self.store.add_event(job_id, "steering_applied",
                                     steer_msg[:300], task_id=task_id)
            dimension = self._budget_dimension(job)
            if dimension:
                return self._exhaust_budget(job_id, task_id, step,
                                            messages, dimension)
            # Targeted retrieval + compaction before the model call.
            # With embedding assist on, retrieval merges semantic
            # recall behind lexical hits and the presented tool
            # set is relevance-gated; both fail soft to today's
            # behavior.
            if assist is not None:
                retrieval = assist.merged_retrieval(
                    job_id, job["workspace"], task["title"])
            else:
                retrieval = _context.targeted_retrieval(
                    self.store, job_id, job["workspace"], task["title"])
            task_state = "job=%s task=%s step=%d failures=%d" % (
                job_id, task["title"], step, failures)
            ctx_budget = self._context_budget(
                job_id, task, task_role, signals, failures)
            context_messages, telemetry = _context.build_context(
                messages[0]["content"] if messages and messages[0].get("role") == "system" else _context.SYSTEM_POLICY,
                task_state, task["criteria"], messages[1:] if messages else [],
                max_tokens_est=ctx_budget,
                retrieval=retrieval,
                assist_guidance=assist_guidance or None)
            tool_schemas = _tools.tool_schemas()
            if assist is not None:
                used_tools = [
                    r["tool"] for r in self.store.journal_list(job_id)
                    if r.get("task_id") == task_id
                    and r.get("status") == "finished"]
                gated = assist.gate_tools(
                    "%s. %s" % (job.get("goal") or "", task["title"]),
                    step_context="step %d; tools used so far: %s" % (
                        step, ", ".join(sorted(set(used_tools))) or "none"),
                    top_k=assist_top_k, used_tools=used_tools)
                if gated is not None:
                    tool_schemas = gated["schemas"]
                    telemetry["embedding_assist"] = {
                        "tools_presented": len(gated["presented"]),
                        "tools_gated_out": len(gated["gated_out"]),
                        "examples": assist_meta.get("examples", 0),
                        "caution": bool(assist_meta.get("caution")),
                        "server": gated.get("server", "unknown"),
                    }
                    presented_key = tuple(gated["presented"])
                    if presented_key != assist_last_presented:
                        assist_last_presented = presented_key
                        self.store.add_event(
                            job_id, "embedding_assist",
                            "tools gated to %d of %d" % (
                                len(gated["presented"]),
                                len(gated["presented"])
                                + len(gated["gated_out"])),
                            task_id=task_id,
                            data={"phase": "tool_gating",
                                  "step": step,
                                  "presented": gated["presented"],
                                  "gated_out": gated["gated_out"],
                                  "scores": gated["scores"],
                                  "server": gated.get("server",
                                                      "unknown")})
            # Reserve the call before the provider request (crash-safe).
            self.store.update_job(job_id, calls=int(job.get("calls") or 0) + 1,
                                  messages=messages)
            step += 1
            request = {"messages": context_messages,
                       "tools": tool_schemas,
                       "max_tokens": 1024, "temperature": 0.2,
                       "complexity": task.get("complexity") or "normal",
                       "failures": failures,
                       "kind": "task", "role": task_role,
                       "preferred_provider": routed_provider,
                       "allow_escalation": (
                           False if predictive_block_cloud
                           else bool(getattr(
                               profile, "allow_escalation", False))),
                       "escalation_signals": dict(signals),
                       "current_provider":
                           self._current_provider_for(job_id),
                       "has_private_data": telemetry.get("has_private_data")}
            if assisted:
                # Grammar-constrained turns on providers that
                # support them (the Router decides by profile);
                # the repair layer covers every other path.
                request["assisted_mode"] = True
                if a_state.get("finish_only_pending"):
                    # Directed finish: criteria already verified,
                    # so constrain the turn to the finish branch
                    # with a bounded completion.
                    request["assisted_finish_only"] = True
                    request["response_format"] = \
                        _assisted.build_finish_response_format()
                    request["max_tokens"] = _assisted.FINISH_MAX_TOKENS
                elif a_state.get("tool_only_pending"):
                    # Directed tool turn: finish attempts keep
                    # failing for missing evidence/work, so
                    # constrain the turn to tool calls only.
                    request["assisted_calls_only"] = True
                    request["response_format"] = \
                        _assisted.build_calls_response_format(
                            tool_schemas)
                    request["max_tokens"] = 768
                elif a_state.get("grammar_relaxed"):
                    # Degenerate-turn escalation: grammar turns
                    # collapsed to empty output repeatedly, so
                    # this turn runs unconstrained with native
                    # tool calls; the repair layer still
                    # validates everything it produces.
                    request["assisted_grammar_relaxed"] = True
                    request["max_tokens"] = 1024
                else:
                    request["response_format"] = \
                        _assisted.build_response_format(tool_schemas)
                    # Bound degenerate whitespace generation:
                    # tool-call JSON fits well under this cap.
                    request["max_tokens"] = 768
            try:
                result = self._call_provider(request, job_id, profile,
                                             disclosure,
                                             telemetry=telemetry,
                                             task_id=task_id)
            except _router.PrivacyBlocked:
                raise
            except Exception as e:
                failures += 1
                self.store.add_event(
                    job_id, "provider_error",
                    _policy.redact_text(str(e))[:300] or type(e).__name__,
                    task_id=task_id)
                if getattr(e, "status", None) in (400, 401, 403, 404) \
                        and not _is_context_overflow(str(e)):
                    # Configuration-class provider failure (bad
                    # model id, no tool-capable endpoint, auth):
                    # retrying cannot heal it and only burns the
                    # retry budget. Fail fast with the provider's
                    # own error so the operator can fix the
                    # profile. 429/5xx/network stay retryable, and
                    # context-overflow 400s keep the compaction
                    # recovery below.
                    self.store.add_event(
                        job_id, "provider_config_error",
                        "HTTP %s: %s" % (e.status, str(e)[:300]),
                        task_id=task_id)
                    self.store.set_status(
                        job_id, "failed",
                        error="provider configuration error: %s"
                              % str(e)[:300])
                    self.store.update_task(task_id, status="failed")
                    return {"status": "failed", "messages": messages}
                if assisted and _is_transport_error(e) \
                        and transport_wait_total < 1200:
                    # The local server died (memory pressure)
                    # and is being restarted by its supervisor.
                    # Waiting for it to return is readiness,
                    # not a model failure: back off without
                    # burning the retry budget, bounded by a
                    # total wait budget so a permanently dead
                    # provider still fails honestly.
                    backoff = min(45 * (3 ** transport_waits), 300)
                    transport_waits += 1
                    transport_wait_total += backoff
                    self.store.add_event(
                        job_id, "assisted_transport_backoff",
                        "transport error; backing off %ds "
                        "(wait %d, %ds waited)" % (
                            backoff, transport_waits,
                            transport_wait_total),
                        task_id=task_id,
                        data={"backoff_s": backoff,
                              "kind": "transport_wait"})
                    time.sleep(backoff)
                    continue
                if _is_loading_error(e) and loading_waits < 30:
                    # Provider is loading its model (503): wait
                    # for readiness instead of burning retries
                    # against a server that cannot answer yet.
                    loading_waits += 1
                    self.store.add_event(
                        job_id, "assisted_transport_backoff",
                        "provider loading model; waiting 20s "
                        "(wait %d)" % loading_waits,
                        task_id=task_id,
                        data={"backoff_s": 20,
                              "kind": "loading_wait"})
                    time.sleep(20)
                    continue
                if _is_context_overflow(str(e)):
                    # The server rejected the prompt as too large.
                    # Retrying the same oversized context only
                    # burns the retry budget: compact the stored
                    # history to half the budget (whole tool
                    # groups, evidence summary preserved), latch
                    # the reasoner role, and continue. Compaction
                    # is progress, so it does not burn a retry
                    # while compactions remain.
                    signals["context_overflow"] = True
                    task_role = "reasoner"
                    self.store.add_event(job_id, "context_overflow",
                                         str(e)[:300], task_id=task_id)
                    overflow_compactions += 1
                    if overflow_compactions <= 4:
                        messages, cinfo = _context.compact_messages(
                            messages,
                            max_tokens_est=max(1000, ctx_budget // 2))
                        self.store.update_job(job_id, messages=messages)
                        self.store.add_event(
                            job_id, "context_compacted",
                            "overflow recovery %d: %s -> %s est tokens"
                            % (overflow_compactions,
                               cinfo.get("before_tokens"),
                               cinfo.get("after_tokens")),
                            task_id=task_id)
                        continue
                if self._retry_budget_exhausted(job_id):
                    if assisted:
                        # The provider died (e.g. local server
                        # lost under memory pressure) after the
                        # evidence was gathered. A verified
                        # completion must not be discarded for
                        # missing prose: finish from evidence
                        # when the verifier passes everything.
                        finished = self._assisted_evidence_finish(
                            job_id, task, messages, step,
                            reason="provider retries exhausted")
                        if finished is not None:
                            return finished
                    return self._exhaust_budget(job_id, task_id, step,
                                                messages, "retries")
                retries += 1
                self.store.record_retry(job_id)
                if retries > max_retries and \
                        budgets.get("max_retries") is None:
                    self.store.set_status(job_id, "interrupted",
                                          error=type(e).__name__)
                    self.store.update_task(task_id, status="interrupted")
                    return {"status": "interrupted", "messages": messages}
                continue
            signals["tool_parse_failures"] += int(
                result.get("tool_parse_failures") or 0)
            if result.get("role") in ("reasoner", "verifier"):
                task_role = "reasoner"
            message = result["message"]
            calls = message.get("tool_calls") or []
            if self.store.interrupt_requested(job_id):
                # The operator interrupted during the provider
                # call. The call's usage is recorded (the provider
                # did the work), but its turn is discarded before
                # any tool executes; resume re-decides with the
                # redirect steering in context. No retry is burned.
                self.store.add_event(
                    job_id, "turn_interrupted",
                    str(message.get("content") or "")[:1000],
                    task_id=task_id,
                    data={"tool_calls": len(calls),
                          "provider": result.get("provider") or "",
                          "model": result.get("model") or ""})
                self._settle_interrupt(job_id, phase="provider_call",
                                       task_id=task_id, step=step,
                                       messages=messages)
                return {"status": "paused", "messages": messages}
            assisted_exhausted = False
            if assisted:
                action = self._assisted_turn(
                    job_id, task, result, messages, step, a_state,
                    tool_schemas)
                if action == "reprompt":
                    continue
                message = result["message"]
                calls = message.get("tool_calls") or []
                if action == "exhausted":
                    # Repairs spent: standard failure accounting
                    # below (parse-failure branch) takes over.
                    assisted_exhausted = True
                    result["tool_parse_failures"] = max(
                        1, int(result.get("tool_parse_failures") or 0))
                    calls = []
                    message = dict(message)
                    message.pop("tool_calls", None)
                    result["message"] = message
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
            # Stream the assistant turn to the console conversation
            # (content + measured call metrics; the event is a
            # display record, never proof of completion).
            self.store.add_event(
                job_id, "assistant_turn",
                str(message.get("content") or "")[:4000],
                task_id=task_id,
                data={"provider": result.get("provider") or "",
                      "model": result.get("model") or "",
                      "role": result.get("role") or task_role,
                      "ttft_s": result.get("ttft_s"),
                      "tokens_per_sec": result.get("tokens_per_sec"),
                      "tool_call_source":
                          result.get("tool_call_source") or "",
                      "switched_from":
                          result.get("switched_from") or "",
                      "tool_calls": len(calls)})
            if not calls and int(result.get("tool_parse_failures") or 0) > 0 \
                    and (not assisted or assisted_exhausted):
                # The model tried to call a tool as content and
                # the call was invalid. That is not a final claim:
                # feed back a correction and retry — escalating
                # to the reasoner role when parse failures trip
                # the threshold (the switch is the recovery, so
                # it does not consume retry budget).
                failures += 1
                self.store.add_event(
                    job_id, "tool_parse_failed",
                    "%d invalid content tool call(s)" %
                    int(result.get("tool_parse_failures") or 0),
                    task_id=task_id,
                    data={"tool_parse_failures":
                          signals["tool_parse_failures"]})
                messages.append({"role": "user", "content":
                                 "[tool call parse failed] Your last "
                                 "message contained an invalid tool "
                                 "call. Emit exactly one valid tool "
                                 "call for an offered tool with JSON "
                                 "object arguments, or finish with a "
                                 "summary."})
                self.store.update_job(job_id, messages=messages)
                if task_role == "worker" and \
                        _router.escalation_triggered(signals)[0]:
                    task_role = "reasoner"
                    self.store.add_event(
                        job_id, "escalation",
                        "tool parse failures escalated to reasoner role",
                        task_id=task_id)
                    continue
                if self._retry_budget_exhausted(job_id):
                    if assisted:
                        finished = self._assisted_evidence_finish(
                            job_id, task, messages, step,
                            reason="parse retries exhausted")
                        if finished is not None:
                            return finished
                    return self._exhaust_budget(job_id, task_id, step,
                                                messages, "retries")
                retries += 1
                self.store.record_retry(job_id)
                continue
            if not calls:
                claim_text = message.get("content") or ""
                claim_ok, problems = True, []
                if assisted:
                    # Assisted claim check: text criteria must
                    # be stated in the summary AND grounded in
                    # gathered evidence. Specific feedback beats
                    # a generic verification failure.
                    evidence = _assisted.evidence_entries(
                        self.store, job_id, task_id)
                    evidence = evidence + [(
                        "tool_schemas",
                        _assisted.contract_text(tool_schemas), {})]
                    claim_ok, problems = _assisted.claim_check(
                        claim_text, task["criteria"], evidence)
                    if claim_ok:
                        _assisted.ground_text_criteria(
                            self.store, job_id, task_id,
                            task["criteria"], evidence)
                    elif a_state["claim_attempts"] < 3:
                        a_state["claim_attempts"] += 1
                        lines = []
                        for problem in problems:
                            if problem["in_evidence"] and \
                                    not problem["in_claim"]:
                                lines.append(
                                    "the evidence shows %r but your "
                                    "summary does not state it; "
                                    "restate the summary including "
                                    "that value" % problem["needle"])
                            elif problem["in_claim"] and \
                                    not problem["in_evidence"]:
                                lines.append(
                                    "your summary states %r but no "
                                    "tool result grounds it yet; "
                                    "gather that evidence with a "
                                    "tool first" % problem["needle"])
                            else:
                                lines.append(
                                    "no evidence yet for %r; gather "
                                    "it with a tool, then state it"
                                    % problem["needle"])
                        if all(p["in_evidence"] for p in problems):
                            # Prose-only fix: evidence exists,
                            # restate the summary (directed
                            # finish turn).
                            a_state["finish_only_pending"] = True
                            reply_hint = (
                                "Reply with exactly one JSON "
                                "object: {\"finish\": "
                                "\"<summary>\"}.")
                        else:
                            # Evidence is missing: finishing
                            # again cannot help. Direct the
                            # next turn to tool calls only.
                            a_state["tool_only_pending"] = True
                            reply_hint = (
                                "Use tools to gather the "
                                "missing evidence first; do "
                                "not finish yet.")
                        messages.append({"role": "user", "content":
                                         "[claim check] The task "
                                         "cannot finish yet: %s. "
                                         "%s"
                                         % ("; ".join(lines),
                                            reply_hint)})
                        self.store.add_event(
                            job_id, "assisted_claim_check",
                            "; ".join(lines)[:300], task_id=task_id,
                            data={"problems": problems,
                                  "attempt":
                                      a_state["claim_attempts"]})
                        self.store.update_job(job_id,
                                              messages=messages)
                        failures += 1
                        self._checkpoint(job_id, task_id, step,
                                         messages)
                        continue
                if assisted and not claim_ok and problems and \
                        all(p["in_evidence"] for p in problems):
                    # Claim attempts spent and every missing
                    # value is grounded in evidence: the work is
                    # verified, only the prose is incomplete.
                    # Falling through would record a
                    # verified_complete whose answer omits the
                    # grounded values. Finish from evidence.
                    finished = self._assisted_evidence_finish(
                        job_id, task, messages, step,
                        reason="claim attempts exhausted")
                    if finished is not None:
                        return finished
                    if not a_state.get("claim_reset_done"):
                        # Evidence finish could not compose:
                        # give the model one fresh round of
                        # directed-finish attempts rather than
                        # verifying a deficient claim.
                        a_state["claim_reset_done"] = True
                        a_state["claim_attempts"] = 0
                        a_state["finish_only_pending"] = True
                        messages.append({
                            "role": "user", "content":
                            "[claim check] Your summary still "
                            "omits grounded values. Restate it "
                            "including every value the evidence "
                            "shows. Reply with exactly one JSON "
                            "object: {\"finish\": \"<summary>\"}."})
                        self.store.update_job(job_id,
                                              messages=messages)
                        failures += 1
                        self._checkpoint(job_id, task_id, step,
                                         messages)
                        continue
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
                # Verification failure is iteration signal, not
                # a terminal state: feed the failing criteria
                # back and let the model fix them, bounded so a
                # stuck model still ends as reported. Without
                # this, a task whose work is 95% done (e.g. the
                # report at the wrong path) ends unverified
                # while the model never learns what failed.
                verify_attempts += 1
                if assisted:
                    a_state["verify_fail_streak"] += 1
                    if a_state["verify_fail_streak"] >= 2:
                        # Repeated finishes against unmet
                        # criteria: direct the next turn to
                        # tool calls only.
                        a_state["tool_only_pending"] = True
                if verify_attempts <= 3 and outcome.get("results"):
                    def _failing_line(r):
                        criterion = r.get("criterion") or {}
                        ctype = criterion.get("type") or "?"
                        detail = r.get("detail") or "failed"
                        argv = criterion.get("argv")
                        if argv:
                            # Name the exact command that must
                            # pass; "exit=1" alone does not say
                            # what the command checks.
                            return "%s [%s]: %s" % (
                                ctype, " ".join(argv), detail)
                        if criterion.get("path"):
                            return "%s %s: %s" % (
                                ctype, criterion["path"], detail)
                        return "%s: %s" % (ctype, detail)

                    failing = [
                        _failing_line(r)
                        for r in outcome.get("results") or []
                        if not r.get("passed")]
                    messages.append({"role": "user", "content":
                                     "[verification failed] Independent "
                                     "verification did not pass. Unmet "
                                     "criteria:\n- %s\nFix these, then "
                                     "finish again with a summary."
                                     % "\n- ".join(failing or [outcome["reason"]])})
                    self.store.add_event(
                        job_id, "verification_feedback",
                        "; ".join(failing)[:300], task_id=task_id)
                    self.store.update_job(job_id, messages=messages)
                    failures += 1
                    self._checkpoint(job_id, task_id, step, messages)
                    continue
                self.store.update_task(task_id, status="reported",
                                       result=claim_text)
                self._checkpoint(job_id, task_id, step, messages)
                return {"status": "reported", "messages": messages}
            # Execute the tool group.
            journal_before = len(self.store.journal_list(job_id)) \
                if assisted else 0
            tool_outcome = self._execute_tool_group(
                job_id, task, calls, messages, profile, step, result)
            messages = tool_outcome["messages"]
            if tool_outcome["status"] == "interrupted":
                self._settle_interrupt(job_id, phase="tool_execution",
                                       task_id=task_id, step=step,
                                       messages=messages)
                return {"status": "paused", "messages": messages}
            if tool_outcome["status"] == "waiting_approval":
                self.store.set_status(job_id, "waiting_approval")
                self.store.update_task(task_id, status="waiting_approval")
                return {"status": "waiting_approval", "messages": messages}
            if tool_outcome["status"] == "cancelled":
                return {"status": "cancelled", "messages": messages}
            if tool_outcome["status"] == "budget_exhausted":
                return self._exhaust_budget(
                    job_id, task_id, step, messages,
                    tool_outcome.get("dimension") or "tool_executions")
            if tool_outcome.get("capability_missing"):
                signals["capability_missing"] = True
            if (tool_outcome["had_error"]
                    or tool_outcome.get("negative")) \
                    and _is_compile_failure(tool_outcome["error_text"]):
                signals["compile_failures"] += 1
            if assisted:
                # A group executed: repair budget resets, and any
                # directed-finish constraint lifts (the model chose
                # tools; criteria state is re-checked below).
                a_state["finish_only_pending"] = False
                # Recovery (read-miss -> list parent), then
                # criteria-met early exit, then the progress
                # guard — all before loop/error accounting, so
                # a satisfied task finishes instead of being
                # paused for wandering.
                a_state["repair_attempts"] = 0
                recovered = self._assisted_recovery(
                    job_id, task, messages, profile, step, a_state,
                    journal_before=journal_before)
                if recovered is not None:
                    return recovered
                early = self._assisted_early_exit(
                    job_id, task, messages, a_state, step)
                if early is not None:
                    return early
                guarded = self._assisted_progress_guard(
                    job_id, task, messages, a_state, step,
                    tool_outcome)
                if guarded is not None:
                    return guarded
                if a_state.pop("stagnation_escalated", False):
                    signals["loop_detected"] = True
                    task_role = "reasoner"
            # Loop detection: same tool+args+result repeated.
            # Counts are cumulative per signature, not just
            # consecutive: an A,B,A,B cycle (two calls alternating)
            # is the same spin as A,A,A and must trip the guard.
            signature = tool_outcome["signature"]
            if signature:
                loop_counts[signature] = loop_counts.get(signature, 0) + 1
            # Per-call counting too: a model re-reading the same
            # files in varying group combinations produces a
            # different group signature every turn and evades
            # group-level detection (switch benchmark). Any
            # single call (tool+args) repeated to the limit is
            # the same spin.
            for call_sig in tool_outcome.get("call_signatures") or []:
                loop_counts[call_sig] = loop_counts.get(call_sig, 0) + 1
                if loop_counts[call_sig] >= LOOP_REPEAT_LIMIT:
                    signature = call_sig
            last_result_hash = tool_outcome["result_hash"]
            if signature and loop_counts.get(signature, 0) >= LOOP_REPEAT_LIMIT:
                if loop_corrections == 0:
                    loop_corrections += 1
                    loop_counts = {}
                    # The correction goes to the reasoner role:
                    # repeating the worker that looped is what
                    # produced the loop.
                    signals["loop_detected"] = True
                    task_role = "reasoner"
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
                messages.append({"role": "user", "content":
                                 "[error diagnosis] %s" % _diagnose_error(tool_outcome["error_text"])})
                if self._retry_budget_exhausted(job_id):
                    return self._exhaust_budget(job_id, task_id, step,
                                                messages, "retries")
                retries += 1
                self.store.record_retry(job_id)
                if retries > max_retries + 2 and \
                        budgets.get("max_retries") is None:
                    self.store.set_status(job_id, "failed",
                                          error="tool retries exhausted")
                    self.store.update_task(task_id, status="failed")
                    return {"status": "failed", "messages": messages}
            elif tool_outcome.get("negative"):
                # The tool ran and reported a negative result
                # (failing tests, nonzero exit, policy denial).
                # That is the normal iteration signal of
                # engineering work: it feeds diagnosis and the
                # escalation failure count, but never the retry
                # budget. Loop detection still stops true spins.
                failures += 1
                messages.append({"role": "user", "content":
                                 "[error diagnosis] %s" % _diagnose_error(tool_outcome["error_text"])})
            else:
                failures = 0
            if _router.escalation_triggered(signals)[0]:
                task_role = "reasoner"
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
        negative = False
        error_text = ""
        capability_missing = False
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
        for call_index, call in enumerate(calls):
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            if self.store.interrupt_requested(job_id):
                # Operator interrupt between calls: remaining calls
                # persist as pending and re-authorize on resume.
                self.store.update_job(job_id,
                                      pending=calls[call_index:],
                                      messages=messages)
                return {"status": "interrupted", "messages": messages,
                        "signature": "", "result_hash": "",
                        "had_error": False, "error_text": "",
                        "capability_missing": capability_missing}
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {"_raw": args}
            except Exception:
                # Models commonly emit literal newlines inside
                # JSON strings (invalid strict JSON, unambiguous
                # intent). Retry leniently before giving up:
                # strict=False accepts control characters in
                # strings. Found by the cloud validation, where
                # a report-writing call failed validation three
                # times on exactly this.
                try:
                    args = json.loads(fn.get("arguments") or "{}",
                                      strict=False)
                    if not isinstance(args, dict):
                        args = {"_raw": args}
                except Exception:
                    args = {"_raw": fn.get("arguments") or ""}
            if set(args) == {"_raw"}:
                # Arguments never became a JSON object (commonly
                # truncated at the output-token cap mid-string).
                # Passing _raw into tool validation yields a
                # misleading "missing required argument"; say
                # what actually happened so the model splits
                # the call instead of repeating it.
                result = {"ok": False,
                          "error": "tool call arguments were not "
                                   "valid JSON (possibly truncated "
                                   "at the output limit); split "
                                   "large content into smaller "
                                   "calls (write the file in parts)"}
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id"),
                                 "content": _tool_content(name, result)})
                self.store.update_job(job_id, messages=messages,
                                      pending=[])
                signatures.append("%s:%s" % (name, _result_hash(args)))
                result_hashes.append(_result_hash(result))
                negative = True
                error_text = result["error"]
                continue
            decision = _policy.authorize(
                name, args, job_id, profile, store=self.store,
                isolation=_executor.isolation_label())
            if decision.needs_approval and \
                    (job.get("config") or {}).get("assisted_mode"):
                # Assisted jobs run autonomously: no operator is
                # in the loop to approve, so parking in
                # waiting_approval would end the job. Treat the
                # gated tool as unavailable feedback; the model
                # adapts with a different tool.
                result = {"ok": False,
                          "error": "tool %s requires operator "
                                   "approval, which is unavailable "
                                   "in this autonomous job; use a "
                                   "different tool" % name,
                          "category": decision.category}
                self.store.add_event(
                    job_id, "assisted_recovery",
                    "approval-gated tool unavailable: %s" % name,
                    task_id=task["id"],
                    data={"kind": "approval_unavailable",
                          "tool": name})
                negative = True
                error_text = result["error"]
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id"),
                                 "content": _tool_content(name, result)})
                signatures.append("%s:%s" % (name, _result_hash(args)))
                result_hashes.append(_result_hash(result))
                continue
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
                # A policy denial is feedback the model adapts to,
                # not a harness failure: no retry burn (loop
                # detection guards against spinning on denials).
                negative = True
                error_text = decision.reason
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id"),
                                 "content": _tool_content(name, result)})
                signatures.append("%s:%s" % (name, _result_hash(args)))
                result_hashes.append(_result_hash(result))
                continue
            # Tool-execution budget: checked before the journal
            # start so a refused call leaves no dangling started
            # row. Remaining calls persist as pending, so
            # authorize_more + resume continues the same group.
            budget = self.store.budget_status(job_id)
            tool_limit = (budget or {}).get("limits", {}).get(
                "tool_executions")
            if tool_limit is not None and \
                    budget["used"]["tool_executions"] >= tool_limit:
                self.store.update_job(job_id,
                                      pending=calls[call_index:],
                                      messages=messages)
                return {"status": "budget_exhausted",
                        "dimension": "tool_executions",
                        "messages": messages, "signature": "",
                        "result_hash": "", "had_error": False,
                        "error_text": "",
                        "capability_missing": capability_missing}
            idem_key = "%s:%s:%d:%s:%s" % (job_id, task["id"], step, name,
                                           _result_hash(args)[:16])
            journal, created = self.store.journal_start(
                job_id, name, _policy.redact_value(args), idem_key,
                idempotent=decision.idempotent, task_id=task["id"])
            if not created and journal["status"] == "finished":
                result = json.loads(journal["result_json"] or "{}")
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id"),
                                 "content": _tool_content(name, result)})
                signatures.append("%s:%s" % (name, _result_hash(args)))
                result_hashes.append(journal["result_hash"])
                continue
            if not created and journal["status"] in (
                    "started", "unknown", "interrupted"):
                # Crash (or an operator interrupt) left this call
                # unfinished. Never blindly replay a non-idempotent
                # action.
                if not decision.idempotent:
                    interrupted = journal["status"] == "interrupted"
                    result = {"ok": False, "unknown": True,
                              "interrupted": interrupted,
                              "error": "interrupted by operator; "
                                       "execution outcome unknown; "
                                       "non-idempotent tool not "
                                       "replayed" if interrupted else
                                       "previous execution outcome "
                                       "unknown; non-idempotent tool "
                                       "not replayed"}
                    self.store.add_event(job_id, "tool_unknown_not_replayed",
                                         name, task_id=task["id"])
                    messages.append({"role": "tool",
                                     "tool_call_id": call.get("id"),
                                     "content": _tool_content(name, result)})
                    signatures.append("%s:%s" % (name, _result_hash(args)))
                    result_hashes.append(_result_hash(result))
                    had_error = True
                    error_text = result["error"]
                    continue
                # Idempotent: safe to execute again under the same key.
            def _make_ctx():
                path_dirs, tools_dir = self._job_tool_dirs(job_id)
                return _tools.ToolContext(
                    workspace, store=self.store, job_id=job_id,
                    task_id=task["id"], step=step, data_dir=self.data_dir,
                    profile=profile,
                    cancel_check=lambda: (
                        (self.store.get_job(job_id) or {}).get(
                            "status") == "cancelling"
                        or self.store.interrupt_requested(job_id)),
                    approval_consumed=bool(approval_consumed),
                    delegate=lambda a: (
                        self.delegate_to_worker(
                            job_id, task["id"], a.get("goal") or "",
                            backend_name=a.get("backend") or "mya-agent",
                            max_calls=a.get("max_calls") or 12)
                        if a.get("backend") else self.delegate(
                            job_id, a.get("goal") or "",
                            max_calls=a.get("max_calls"),
                            criteria=a.get("criteria") or [])),
                    verify=lambda a: _verifier.verify_criteria(
                        self.store, job_id, workspace,
                        a.get("criteria") or task["criteria"],
                        task_id=task["id"], data_dir=self.data_dir),
                    path_dirs=path_dirs, tools_dir=tools_dir,
                    capability_fetcher=self.capability_fetcher)

            def _emit_output(result):
                chunks = []
                for key in ("stdout", "stderr", "content", "output"):
                    value = result.get(key)
                    if isinstance(value, str) and value.strip():
                        chunks.append(value)
                if result.get("error"):
                    chunks.append(str(result["error"]))
                if chunks:
                    self.store.add_event(
                        job_id, "tool_output", name, task_id=task["id"],
                        data={"tool": name,
                              "output": "\n".join(chunks)[:4000]})

            def _run_once(journal_key):
                # Every actual execution counts against the
                # tool-execution budget (cached journal replays
                # and policy denials never reach here).
                self.store.record_tool_execution(job_id)
                try:
                    outcome = _tools.execute_tool(_make_ctx(), name, args)
                except Exception as e:
                    # An exception inside the tool handler is a
                    # harness failure (the only tool-result class
                    # that burns the retry budget); tools that
                    # validate and report their own errors return
                    # feedback the model iterates on.
                    outcome = {"ok": False, "harness_error": True,
                               "error": "%s: %s" % (type(e).__name__, e)}
                outcome = _policy.redact_value(outcome)
                if outcome.get("cancelled") and \
                        self.store.interrupt_requested(job_id):
                    # The operator interrupted this execution: the
                    # process group was killed mid-run, so side
                    # effects are unknown. Journal it interrupted
                    # (never finished) so resume treats it honestly.
                    outcome = {
                        "ok": False, "interrupted": True,
                        "unknown": True,
                        "error": "interrupted by operator during "
                                 "execution; outcome unknown",
                        "stdout": outcome.get("stdout") or "",
                        "stderr": outcome.get("stderr") or ""}
                    self.store.journal_mark_interrupted(
                        journal_key, outcome)
                    status_text = "interrupted"
                else:
                    status_text = "ok" if outcome.get("ok") else "error"
                    if outcome.get("exit_code") is not None:
                        status_text = "exit:%s" % outcome.get(
                            "exit_code")
                    self.store.journal_finish(journal_key, outcome,
                                              exit_status=status_text)
                try:
                    _receipts.issue_receipt(
                        self.store, self.data_dir, job_id, journal_key,
                        tool=name, task_id=task["id"], step=step,
                        provider=provider_result.get("provider", ""),
                        model=provider_result.get("model", ""),
                        policy_decision=decision.to_dict(),
                        exit_status=status_text,
                        artifact_hashes=([outcome["sha256"]]
                                         if outcome.get("sha256") else []),
                        detail=str(outcome.get("error")
                                   or outcome.get("path") or "")[:300])
                except Exception:
                    self.store.add_event(job_id, "receipt_failed", name,
                                         task_id=task["id"])
                _emit_output(outcome)
                return outcome

            result = _run_once(idem_key)
            if _assisted.enabled_for(job) and decision.idempotent \
                    and "isolation unavailable" in str(
                        result.get("error") or ""):
                # The sandbox backend failed to start (guest
                # boot under memory pressure): transient
                # infrastructure, not a tool verdict. One
                # delayed retry of the idempotent call.
                self.store.add_event(
                    job_id, "assisted_recovery",
                    "isolation unavailable for %s; retrying "
                    "once after 30s" % name, task_id=task["id"],
                    data={"kind": "isolation_retry",
                          "tool": name})
                time.sleep(30)
                retry_key = idem_key + ":isolation-retry"
                self.store.journal_start(
                    job_id, name, _policy.redact_value(args),
                    retry_key, idempotent=True,
                    task_id=task["id"])
                result = _run_once(retry_key)
            if result.get("interrupted") or \
                    self.store.interrupt_requested(job_id):
                # The interrupted (or just-finished) call stays
                # pending: on resume it re-authorizes and the
                # journal decides — finished rows replay their
                # cached result, interrupted idempotent calls
                # re-run, interrupted non-idempotent calls are
                # reported unknown. Its tool result is appended
                # then, never now.
                self.store.update_job(job_id,
                                      pending=calls[call_index:],
                                      messages=messages)
                return {"status": "interrupted", "messages": messages,
                        "signature": "", "result_hash": "",
                        "had_error": False, "error_text": "",
                        "capability_missing": capability_missing}
            # Missing-binary recovery: detect the capability, install
            # it (workspace-local autonomously; host via approval),
            # and retry the step once. The detection, install, and
            # retry are journaled steps with receipts — not magic.
            missing = result.get("missing_binary") if isinstance(
                result, dict) else None
            if missing and not result.get("ok"):
                from . import capabilities as _capabilities
                capability = (_capabilities.capability_for_binary(missing)
                              or _capabilities.capability_for_tool(name))
                attempts_key = (job_id, capability)
                if capability and self._capability_attempts.get(
                        attempts_key, 0) < 2:
                    self._capability_attempts[attempts_key] = (
                        self._capability_attempts.get(attempts_key, 0) + 1)
                    self.store.add_event(
                        job_id, "capability_missing", capability,
                        task_id=task["id"],
                        data={"tool": name, "binary": missing})
                    ensured = self._ensure_capability_runtime(
                        job_id, task, capability, profile, workspace,
                        step=step)
                    if ensured["status"] == "needs_approval":
                        approval = ensured.get("approval") or {}
                        self.store.add_event(
                            job_id, "approval_required",
                            "install_capability", task_id=task["id"],
                            data={"approval_id": approval.get("id"),
                                  "category": "host_privileged",
                                  "capability": capability})
                        self.store.update_job(job_id, pending=[call],
                                              messages=messages)
                        return {"status": "waiting_approval",
                                "messages": messages, "signature": "",
                                "result_hash": "", "had_error": False,
                                "error_text": ""}
                    if ensured["status"] in ("present", "installed"):
                        retry_key = idem_key + ":capretry"
                        self.store.journal_start(
                            job_id, name, _policy.redact_value(args),
                            retry_key, idempotent=decision.idempotent,
                            task_id=task["id"])
                        result = _run_once(retry_key)
                        result["capability_recovery"] = {
                            "capability": capability,
                            "status": ensured["status"],
                            "detail": ensured.get("detail") or ""}
                    else:
                        capability_missing = True
                        result["capability_recovery"] = {
                            "capability": capability,
                            "status": ensured["status"],
                            "detail": ensured.get("detail") or ""}
                elif not capability:
                    # A binary is missing and no capability covers
                    # it: escalation signal for the next call.
                    capability_missing = True
            if not result.get("ok"):
                # Negative results are information the model
                # iterates on: failing tests, nonzero exits,
                # policy denials, validation rejections (bad
                # path, unknown argument), and missing binaries
                # that survived capability recovery. They feed
                # diagnosis/escalation but never burn the retry
                # budget — burning retries on them kills debugging
                # missions while the model is mid-iteration. Only
                # harness-level failures burn retries: an
                # exception inside the tool handler
                # (harness_error), a sandbox setup failure
                # (sandbox_error), or a timeout. Loop detection
                # guards against spinning on feedback.
                if result.get("harness_error") \
                        or result.get("sandbox_error") \
                        or result.get("timed_out"):
                    had_error = True
                else:
                    negative = True
                error_text = str(result.get("error") or result.get("stderr") or "")
            messages.append({"role": "tool", "tool_call_id": call.get("id"),
                             "content": _tool_content(name, result)})
            self.store.update_job(job_id, messages=messages, pending=[])
            signatures.append("%s:%s" % (name, _result_hash(args)))
            result_hashes.append(_result_hash(result))
        signature = "|".join(signatures)
        combined_hash = _result_hash(result_hashes)
        return {"status": "ok", "messages": messages,
                "signature": signature + ":" + combined_hash[:12],
                "call_signatures": list(signatures),
                "result_hash": combined_hash,
                "had_error": had_error, "negative": negative,
                "error_text": error_text,
                "capability_missing": capability_missing}
