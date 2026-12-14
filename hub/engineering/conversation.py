"""Conversational layer for the CETI code console.

The operator talks to a job while it works. Answers are grounded
in the job's recorded state — task graph, events, diffs, verifier
results, receipts, budget, and targeted code retrieval — and cite
that evidence with stable tags ([E1], [E2], ...). When the job
state does not answer a question, the layer says so instead of
confabulating. Q&A routes through the existing router (REASONER
role, local-first) and counts against job budgets like any other
provider call; when no provider can answer, a deterministic state
summary is returned and labelled as such.

Chat steering is extraction + confirmation, never direct control:
an imperative message becomes a proposed steering action shown
back to the operator, and only a confirmation applies it (through
the existing steering path, at the next step boundary, or
immediately via interrupt). Chat can never grant capabilities or
bypass an approval — every tool call still goes through policy
authorization in the runtime.

Clarification: when a mission's scope is ambiguous, the planner
may ask up to three questions before executing. Assessment is
deterministic; question wording is model-generated when a
provider is available, with deterministic templates as fallback.
Answers fold into the objective and (when they carry explicit
criterion syntax) the acceptance criteria. Skipping always works.
"""
import json
import re
import time
import uuid

from . import context as _context
from . import policy as _policy
from . import receipts as _receipts

MAX_QUESTION_CHARS = 4000
MAX_ANSWER_CHARS = 6000
MAX_CLARIFICATION_QUESTIONS = 3
_EVIDENCE_CHAR_BUDGET = 15000

# Events worth surfacing as chat evidence (the rest is noise for
# Q&A purposes: heartbeats, receipt bookkeeping, raw status).
_EVIDENCE_EVENT_KINDS = (
    "planned", "assistant_turn", "verification",
    "verification_feedback", "provider_error",
    "provider_config_error", "loop_detected", "loop_correction",
    "model_switch", "steering_applied", "approval_required",
    "authorization_denied", "budget_exhausted",
    "budget_authorized", "tool_parse_failed", "escalation",
    "context_overflow", "capability_missing", "deterministic_step",
    "host_detected", "tablet_detected", "adb_audit",
    "interrupted", "interrupt_requested", "turn_interrupted",
    "clarification_asked", "clarification_answered",
    "clarification_skipped", "tool_unknown_not_replayed",
    "worker_delegation", "model_review",
)


# ---- evidence pack -------------------------------------------------------

def _clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def build_evidence(store, job_id, question=""):
    """Assemble the grounded evidence pack for a chat question.

    Returns a list of items {tag, kind, ref, label, text}. Tags
    are stable within one answer ([E1], [E2], ... in pack order)
    and refs point at real records (task ids, event seqs, file
    paths, receipt ids) so citations are checkable.
    """
    job = store.get_job(job_id)
    if job is None:
        return []
    items = []

    def add(kind, ref, label, text):
        items.append({"tag": "E%d" % (len(items) + 1), "kind": kind,
                      "ref": ref, "label": label,
                      "text": _policy.redact_text(str(text or ""))})

    config = job.get("config") or {}
    budget = store.budget_status(job_id) or {}
    used = budget.get("used") or {}
    limits = budget.get("limits") or {}
    add("job", job_id, "Job state",
        "status=%s goal=%r calls=%s/%s tokens_in=%s tokens_out=%s "
        "tool_executions=%s/%s elapsed_s=%s exhausted=%s" % (
            job.get("status"), _clip(job.get("goal"), 400),
            job.get("calls"), limits.get("calls"),
            used.get("input_tokens"), used.get("output_tokens"),
            used.get("tool_executions"), limits.get("tool_executions"),
            budget.get("elapsed_seconds"),
            budget.get("exhausted_dimension") or "none"))
    criteria = job.get("criteria") or []
    if criteria:
        add("criteria", job_id, "Acceptance criteria",
            json.dumps(criteria, default=str)[:1200])
    for task in store.list_tasks(job_id)[:30]:
        add("task", task["id"],
            "Task: %s (%s)" % (_clip(task.get("title"), 120),
                               task.get("status")),
            "status=%s kind=%s complexity=%s result=%s" % (
                task.get("status"), task.get("kind") or "model",
                task.get("complexity"),
                _clip(task.get("result"), 400)))
    for row in store.list_verifications(job_id)[-12:]:
        crit = row.get("criterion") or {}
        add("verification", row.get("task_id") or job_id,
            "Verification: %s" % ("passed" if row.get("passed")
                                  else "FAILED"),
            "criterion=%s passed=%s detail=%s" % (
                json.dumps(crit, default=str)[:300],
                bool(row.get("passed")),
                _clip(row.get("detail"), 300)))
    events = [e for e in store.list_events(job_id, 500)
              if e.get("kind") in _EVIDENCE_EVENT_KINDS]
    for event in events[-25:]:
        data = event.get("data") or {}
        detail = event.get("detail") or ""
        if data.get("diff"):
            detail = str(data["diff"])
        add("event", str(event.get("seq")),
            "Event #%s %s" % (event.get("seq"), event.get("kind")),
            _clip(detail, 700))
    # Latest diff anywhere in the event stream (explain-this-diff).
    for event in reversed(store.list_events(job_id, 500)):
        data = event.get("data") or {}
        result = str(data.get("diff") or event.get("detail") or "")
        if "diff --git" in result or "\n@@" in result:
            add("diff", str(event.get("seq")),
                "Latest recorded diff (event #%s)" % event.get("seq"),
                _clip(result, 2500))
            break
    journal = store.journal_list(job_id)
    for row in journal[-10:]:
        add("tool_execution", row.get("idempotency_key") or "",
            "Tool: %s (%s)" % (row.get("tool"), row.get("status")),
            "tool=%s status=%s exit=%s result=%s" % (
                row.get("tool"), row.get("status"),
                row.get("exit_status"),
                _clip(row.get("result_json"), 400)))
    receipts = store.list_receipts(job_id)
    if receipts:
        add("receipts", job_id, "REGULA receipts",
            "%d receipts issued; latest ids: %s" % (
                len(receipts),
                ", ".join(r["id"][:8] for r in receipts[-5:])))
    pending_approvals = _pending_approvals(store, job_id)
    for approval in pending_approvals[:5]:
        add("approval", approval.get("id") or "",
            "Pending approval: %s" % (approval.get("tool") or ""),
            "tool=%s category=%s target=%s status=pending" % (
                approval.get("tool"), approval.get("category"),
                approval.get("target")))
    if job.get("report"):
        add("report", job_id, "Model report (claim, not proof)",
            _clip(job.get("report"), 1500))
    if job.get("error"):
        add("error", job_id, "Job error", _clip(job.get("error"), 500))
    workspace = job.get("workspace") or ""
    if workspace and question:
        try:
            retrieval = _context.targeted_retrieval(
                store, job_id, workspace, question, max_excerpts=4)
            for excerpt in retrieval.get("excerpts") or []:
                add("code", excerpt.get("path") or "",
                    "Code: %s:%s-%s" % (excerpt.get("path"),
                                        excerpt.get("start_line"),
                                        excerpt.get("end_line")),
                    _clip(excerpt.get("text"), 1200))
        except Exception:
            pass
    # Enforce the character budget from the tail (job/tasks/
    # verifications are the highest-value evidence and sit first).
    total = 0
    bounded = []
    for item in items:
        total += len(item["text"]) + len(item["label"]) + 24
        if total > _EVIDENCE_CHAR_BUDGET and len(bounded) >= 6:
            break
        bounded.append(item)
    return bounded


def _pending_approvals(store, job_id):
    out = []
    seen = set()
    get_approval = getattr(store, "get_approval", None)
    if not callable(get_approval):
        return out
    for event in store.list_events(job_id, 500):
        if event.get("kind") != "approval_requested":
            continue
        aid = (event.get("data") or {}).get("approval_id")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        try:
            raw = get_approval(aid)
        except Exception:
            raw = None
        if isinstance(raw, dict) and raw.get("status") == "pending":
            out.append(raw)
    return out


def render_evidence(items):
    lines = []
    for item in items:
        lines.append("[%s] (%s %s) %s\n%s" % (
            item["tag"], item["kind"], item["ref"], item["label"],
            item["text"]))
    return "\n\n".join(lines)


def parse_citations(answer, items):
    """Map [E#] tags in an answer to evidence items.

    Only tags that exist in the pack survive; invented tags are
    dropped and counted, never presented as citations.
    """
    by_tag = {item["tag"]: item for item in items}
    citations = []
    seen = set()
    invalid = 0
    for match in re.finditer(r"\[(E\d+)\]", str(answer or "")):
        tag = match.group(1)
        if tag not in by_tag:
            invalid += 1
            continue
        if tag in seen:
            continue
        seen.add(tag)
        item = by_tag[tag]
        citations.append({"tag": tag, "kind": item["kind"],
                          "ref": item["ref"], "label": item["label"]})
    return citations, invalid


# ---- deterministic fallback ----------------------------------------------

def deterministic_summary(store, job_id, items):
    """A state summary built only from recorded evidence.

    Used when no provider can answer (model down, privacy gate,
    budget exhausted). It answers status / what's-left / what-
    failed questions from the record and says plainly that no
    model answer was produced.
    """
    job = store.get_job(job_id) or {}
    tasks = store.list_tasks(job_id)
    done = [t for t in tasks if t.get("status") == "verified_complete"]
    remaining = [t for t in tasks
                 if t.get("status") not in ("verified_complete",)]
    lines = ["Recorded state (no model answer — deterministic "
             "summary from job evidence):"]
    lines.append("- Status: %s. Goal: %s" % (
        job.get("status"), _clip(job.get("goal"), 200)))
    lines.append("- Tasks: %d/%d verified complete." % (
        len(done), len(tasks)))
    for task in remaining[:6]:
        lines.append("  - remaining: %s (%s)" % (
            _clip(task.get("title"), 120), task.get("status")))
    failures = [e for e in store.list_events(job_id, 500)
                if e.get("kind") in ("provider_error",
                                     "verification_feedback",
                                     "loop_detected", "budget_exhausted",
                                     "authorization_denied")]
    if failures:
        last = failures[-1]
        lines.append("- Latest recorded failure: %s — %s" % (
            last.get("kind"), _clip(last.get("detail"), 240)))
    verifications = store.list_verifications(job_id)
    failed = [v for v in verifications if not v.get("passed")]
    if failed:
        lines.append("- Failing verifications: %d (latest: %s)" % (
            len(failed), _clip(failed[-1].get("detail"), 200)))
    receipts = store.list_receipts(job_id)
    lines.append("- Receipts issued: %d." % len(receipts))
    budget = store.budget_status(job_id) or {}
    if budget.get("exhausted_dimension"):
        lines.append("- Budget exhausted: %s (authorize more to "
                     "continue)." % budget["exhausted_dimension"])
    lines.append("The job state doesn't answer beyond this record; "
                 "a model answer needs a reachable provider and "
                 "remaining budget.")
    return "\n".join(lines)


# ---- steering intent extraction -------------------------------------------

_STEER_PREFIX_RE = re.compile(r"^\s*(steer|steering)\s*:\s*", re.I)
_QUESTION_START_RE = re.compile(
    r"^\s*(what|why|how|when|where|who|which|whose|is|are|was|"
    r"were|did|does|do|can|could|should|would|explain|describe|"
    r"summarize|tell me|show me|list)\b", re.I)
_IMPERATIVE_RE = re.compile(
    r"\b(stop|don'?t|do not|avoid|never|use|switch|try|add|"
    r"remove|skip|focus|prioritize|prefer|change|replace|drop|"
    r"ignore|keep|make sure|be sure|instead|rather than|"
    r"from now on|next time|go with|continue with|write|run|"
    r"check|fix|look at|investigate|implement|create|delete|"
    r"rename|move|update|refactor|test|fetch|download|install|"
    r"read|open|build|patch|edit|verify|include|exclude|set|"
    r"merge|convert|generate|document|migrate|port|audit|"
    r"review|publish|deploy|commit|save|load|restart|retry|"
    r"revert|undo|apply)\b", re.I)


def extract_steering_intent(message):
    """Classify a chat message: question, steering, or both.

    Deterministic and conservative about *applying* anything: a
    detected intent only ever becomes a proposal the operator
    confirms. Returns {is_steering, steering_text, has_question,
    reason}.
    """
    text = str(message or "").strip()
    prefix = _STEER_PREFIX_RE.match(text)
    if prefix:
        steering = text[prefix.end():].strip()
        return {"is_steering": bool(steering),
                "steering_text": steering[:MAX_QUESTION_CHARS],
                "has_question": "?" in steering,
                "reason": "explicit steer: prefix"}
    has_question = "?" in text or bool(_QUESTION_START_RE.match(text))
    imperative = _IMPERATIVE_RE.search(text)
    # A bare question ("why did you use X?") is not steering even
    # though it contains an imperative verb; steering needs an
    # imperative that is not just the question's verb. Heuristic:
    # an imperative match in a non-question sentence, or a strong
    # directive phrase anywhere.
    strong = re.search(
        r"\b(stop|don'?t|do not|instead|rather than|from now on|"
        r"make sure|switch to|use .+ instead|add a test|"
        r"try the|try a|try an)\b", text, re.I)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text)
                 if s.strip()]
    imperative_sentence = any(
        _IMPERATIVE_RE.search(s) and "?" not in s for s in sentences)
    is_steering = bool(strong) or imperative_sentence
    if has_question and not strong and not imperative_sentence:
        is_steering = False
    if not imperative and not strong:
        is_steering = False
    return {"is_steering": bool(is_steering),
            "steering_text": text[:MAX_QUESTION_CHARS]
            if is_steering else "",
            "has_question": bool(has_question),
            "reason": ("directive phrase" if strong else
                       "imperative sentence" if imperative_sentence
                       else "question" if has_question else "comment")}


# ---- steering proposals -----------------------------------------------------

def create_proposal(store, job_id, steering_text):
    proposal_id = uuid.uuid4().hex
    store.add_event(
        job_id, "steering_proposed", steering_text[:500],
        data={"proposal_id": proposal_id,
              "text": steering_text[:MAX_QUESTION_CHARS],
              "source": "chat"})
    return {"proposal_id": proposal_id, "text": steering_text,
            "status": "pending"}


def pending_proposals(store, job_id):
    proposals = {}
    order = []
    for event in store.list_events(job_id, 1000):
        kind = event.get("kind")
        data = event.get("data") or {}
        pid = data.get("proposal_id")
        if not pid:
            continue
        if kind == "steering_proposed":
            proposals[pid] = {"proposal_id": pid,
                              "text": data.get("text") or
                              event.get("detail") or "",
                              "status": "pending",
                              "created_at": event.get("created_at")}
            order.append(pid)
        elif kind in ("steering_confirmed", "steering_dismissed") \
                and pid in proposals:
            proposals[pid]["status"] = (
                "confirmed" if kind == "steering_confirmed"
                else "dismissed")
    return [proposals[pid] for pid in order
            if proposals[pid]["status"] == "pending"]


def confirm_proposal(runtime, job_id, proposal_id, interrupt=False):
    """Apply a confirmed chat steering proposal.

    Confirmation routes through the existing steering path (applied
    at the next step boundary) or, with interrupt=True, through
    the operator interrupt (in-flight step cancelled, redirect
    applied on resume). It never grants capabilities: tool calls
    the steering inspires still pass policy authorization and
    approvals in the runtime.
    """
    store = runtime.store
    pending = {p["proposal_id"]: p
               for p in pending_proposals(store, job_id)}
    proposal = pending.get(proposal_id)
    if proposal is None:
        return {"ok": False, "error": "proposal not pending"}
    store.add_event(job_id, "steering_confirmed",
                    proposal["text"][:500],
                    data={"proposal_id": proposal_id,
                          "interrupt": bool(interrupt)})
    try:
        _receipts.issue_receipt(
            store, runtime.data_dir, job_id,
            "%s:chat-steer:%s" % (job_id, proposal_id),
            tool="chat_steering", step=0, provider="", model="",
            policy_decision={"category": "operator",
                             "allowed": True,
                             "reason": "operator-confirmed chat "
                                       "steering"},
            exit_status="ok", detail=proposal["text"][:300])
    except Exception:
        store.add_event(job_id, "receipt_failed", "chat_steering")
    if interrupt:
        result = runtime.interrupt(job_id, redirect=proposal["text"])
        return {"ok": True, "proposal_id": proposal_id,
                "applied": "interrupt", "interrupt": result}
    store.add_steering(job_id, proposal["text"])
    return {"ok": True, "proposal_id": proposal_id,
            "applied": "next_step_boundary"}


def dismiss_proposal(store, job_id, proposal_id):
    pending = {p["proposal_id"]: p
               for p in pending_proposals(store, job_id)}
    if proposal_id not in pending:
        return {"ok": False, "error": "proposal not pending"}
    store.add_event(job_id, "steering_dismissed", "",
                    data={"proposal_id": proposal_id})
    return {"ok": True, "proposal_id": proposal_id,
            "status": "dismissed"}


# ---- chat Q&A ----------------------------------------------------------------

# The exact refusal the chat model is instructed to give when
# the evidence pack does not answer the question. It is an
# intentional, honest answer — the console renders it clean,
# without the "No citations" warning real uncited answers get.
REFUSAL_TEXT = "The job state doesn't answer that."


def is_refusal(answer):
    """True when a chat answer is the instructed refusal."""
    return isinstance(answer, str) and \
        answer.strip().startswith(REFUSAL_TEXT)


_CHAT_SYSTEM = (
    "You answer an operator's questions about one CETI engineering "
    "job. Use ONLY the evidence pack provided. Cite evidence tags "
    "like [E3] for every factual claim you make. If the evidence "
    "does not answer the question, say exactly: \"" + REFUSAL_TEXT +
    "\" and name what is missing. Never invent "
    "file contents, test results, statuses, or intentions that "
    "are not in the evidence. Model reports in the evidence are "
    "claims, not proof; verifier results and receipts are proof. "
    "Be concise and specific.")


def chat(runtime, job_id, message):
    """Answer an operator chat message about a job.

    Returns {ok, answer, citations, invalid_citations, refusal,
    provider, model, fallback, proposal, usage}. Steering intents
    in the message create a pending proposal (never applied here).
    `refusal` marks the instructed "job state doesn't answer
    that" answer so the console renders it without the
    no-citations warning.
    """
    store = runtime.store
    job = store.get_job(job_id)
    if job is None:
        return {"ok": False, "error": "job not found"}
    if not isinstance(message, str) or not message.strip() \
            or len(message) > MAX_QUESTION_CHARS:
        return {"ok": False,
                "error": "message must contain 1-%d characters"
                         % MAX_QUESTION_CHARS}
    message = message.strip()
    store.add_event(job_id, "chat_question", message[:1000],
                    data={"chars": len(message)})
    intent = extract_steering_intent(message)
    proposal = None
    if intent["is_steering"]:
        proposal = create_proposal(store, job_id,
                                   intent["steering_text"])
    needs_answer = intent["has_question"] or not intent["is_steering"]
    if not needs_answer:
        answer = ("I read that as a steering instruction. Confirm "
                  "the proposed steering to apply it — nothing "
                  "changes until you do.")
        store.add_event(job_id, "chat_answer", answer[:2000],
                        data={"fallback": False, "citations": [],
                              "proposal_id":
                                  proposal["proposal_id"]})
        return {"ok": True, "answer": answer, "citations": [],
                "invalid_citations": 0, "refusal": False,
                "provider": "", "model": "",
                "fallback": False, "proposal": proposal,
                "usage": {}}
    items = build_evidence(store, job_id, message)
    dimension = runtime._budget_dimension(job)
    if dimension:
        answer = deterministic_summary(store, job_id, items)
        store.add_event(job_id, "chat_answer", answer[:2000],
                        data={"fallback": True,
                              "budget_exhausted": dimension,
                              "citations": [],
                              "proposal_id": (proposal or {}).get(
                                  "proposal_id")})
        return {"ok": True, "answer": answer, "citations": [],
                "invalid_citations": 0, "refusal": False,
                "provider": "", "model": "",
                "fallback": True, "budget_exhausted": dimension,
                "proposal": proposal, "usage": {}}
    config = job.get("config") or {}
    profile = _policy.CapabilityProfile.from_dict(
        config.get("profile") or {})
    disclosure = config.get("disclosure_policy") or "local_only"
    prompt = ("Operator question: %s\n\nEvidence pack:\n%s" % (
        message, render_evidence(items)))
    request = {"messages": [
                   {"role": "system", "content": _CHAT_SYSTEM},
                   {"role": "user", "content": prompt}],
               "max_tokens": 1024, "temperature": 0.0,
               "kind": "chat", "role": "reasoner",
               "complexity": "normal", "failures": 0,
               "has_private_data": True}
    store.update_job(job_id, calls=int(job.get("calls") or 0) + 1)
    try:
        result = runtime._call_provider(
            request, job_id, profile, disclosure)
    except Exception as e:
        answer = deterministic_summary(store, job_id, items)
        store.add_event(
            job_id, "chat_answer", answer[:2000],
            data={"fallback": True, "citations": [],
                  "error": _policy.redact_text(str(e))[:200],
                  "proposal_id": (proposal or {}).get(
                      "proposal_id")})
        return {"ok": True, "answer": answer, "citations": [],
                "invalid_citations": 0, "refusal": False,
                "provider": "", "model": "",
                "fallback": True, "proposal": proposal, "usage": {}}
    answer = str((result.get("message") or {}).get("content")
                 or "").strip()[:MAX_ANSWER_CHARS]
    if not answer:
        answer = deterministic_summary(store, job_id, items)
        fallback = True
    else:
        fallback = False
    citations, invalid = parse_citations(answer, items)
    refusal = is_refusal(answer) and not fallback
    usage = result.get("usage") or {}
    store.add_event(
        job_id, "chat_answer", answer[:2000],
        data={"provider": result.get("provider", ""),
              "model": result.get("model", ""),
              "fallback": fallback,
              "refusal": refusal,
              "citations": ",".join(c["tag"] for c in citations),
              "citation_labels": {c["tag"]: c["label"]
                                  for c in citations},
              "invalid_citations": invalid,
              "proposal_id": (proposal or {}).get("proposal_id")})
    return {"ok": True, "answer": answer, "citations": citations,
            "invalid_citations": invalid, "refusal": refusal,
            "provider": result.get("provider", ""),
            "model": result.get("model", ""),
            "fallback": fallback, "proposal": proposal,
            "usage": {k: usage.get(k) for k in
                      ("prompt_tokens", "completion_tokens",
                       "total_tokens")}}


def chat_history(store, job_id):
    """Chat transcript + pending proposals + clarification state."""
    entries = []
    for event in store.list_events(job_id, 1000):
        kind = event.get("kind")
        if kind not in ("chat_question", "chat_answer",
                        "steering_proposed", "steering_confirmed",
                        "steering_dismissed", "interrupted",
                        "interrupt_requested", "turn_interrupted",
                        "clarification_asked",
                        "clarification_answered",
                        "clarification_skipped"):
            continue
        data = event.get("data") or {}
        citations = data.get("citations") or []
        if isinstance(citations, str):
            citations = [t for t in citations.split(",") if t]
        labels = data.get("citation_labels") or {}
        entries.append({
            "seq": event.get("seq"), "kind": kind,
            "time": event.get("created_at"),
            "text": event.get("detail") or "",
            "data": {k: data.get(k) for k in
                     ("proposal_id", "fallback", "refusal",
                      "invalid_citations",
                      "provider", "model", "phase", "interrupt",
                      "budget_exhausted") if k in data},
        })
        entries[-1]["data"]["citations"] = [
            {"tag": t, "label": labels.get(t) or t} for t in citations]
    return {"entries": entries[-100:],
            "pending_proposals": pending_proposals(store, job_id),
            "clarification": store.get_clarification(job_id),
            "interrupt": store.interrupt_record(job_id)}


# ---- clarification -------------------------------------------------------------

_VAGUE_MARKERS = ("improve", "make it better", "clean up", "cleanup",
                  "optimize", "optimise", "enhance", "polish",
                  "tidy", "fix it", "fix things", "refactor")
_DELIVERABLE_MARKERS = ("test", "report", "file", "write", "create",
                        "add", "implement", "build", "fix", "audit",
                        "script", "command", "document", "migrate",
                        "port", "generate", "produce")
_SCOPE_MARKERS = ("everything", "the whole", "entire", "all the",
                  "whole codebase", "whole project")


def assess_ambiguity(goal, criteria=None):
    """Deterministic scope-ambiguity assessment.

    Returns (ambiguous, reasons). Conservative: precise missions
    (named files, tests, deliverables, criteria) never trigger
    questions; vague ones ask at most three.
    """
    text = str(goal or "").strip()
    lower = text.lower()
    words = text.split()
    reasons = []
    has_criteria = bool(criteria)
    has_path = bool(re.search(r"[\w.-]+/[\w./-]+", text)) or bool(
        re.search(r"\b[\w-]+\.(py|js|ts|md|json|html|css|c|h|rs|go|"
                  r"sh|txt|toml|yaml|yml)\b", lower))
    if len(words) < 6 and not has_criteria and not has_path:
        reasons.append("very short objective with no acceptance "
                       "criteria")
    vague = [m for m in _VAGUE_MARKERS if m in lower]
    if vague and not has_path and not has_criteria:
        reasons.append("vague improvement goal (%s) with no named "
                       "target" % vague[0])
    if not has_criteria and not has_path and not any(
            m in lower for m in _DELIVERABLE_MARKERS):
        reasons.append("no acceptance criteria and no concrete "
                       "deliverable named")
    if any(m in lower for m in _SCOPE_MARKERS) and not has_criteria:
        reasons.append("unbounded scope with no acceptance criteria")
    return bool(reasons), reasons


_TEMPLATE_QUESTIONS = (
    ("target", "Which files, modules, or area should this focus on?"),
    ("done", "What does done look like — a passing test, a file, "
             "a report, or a behavior change?"),
    ("constraints", "Any constraints: libraries to use or avoid, "
                    "style rules, or things not to touch?"),
)


def _template_questions(reasons):
    picked = []
    joined = " ".join(reasons)
    if "target" in joined or "short" in joined or "scope" in joined:
        picked.append(_TEMPLATE_QUESTIONS[0])
    if "criteria" in joined or "deliverable" in joined \
            or "short" in joined:
        picked.append(_TEMPLATE_QUESTIONS[1])
    picked.append(_TEMPLATE_QUESTIONS[2])
    seen = set()
    out = []
    for qid, text in picked:
        if qid in seen:
            continue
        seen.add(qid)
        out.append({"id": qid, "text": text})
    return out[:MAX_CLARIFICATION_QUESTIONS]


def clarification_questions(runtime, job_id, goal, criteria,
                            excerpts_text, profile, disclosure):
    """Up to three clarifying questions for an ambiguous mission.

    Model-generated when a provider answers (counts against the
    job budget); deterministic templates otherwise. Never raises:
    clarification must not block job creation.
    """
    _ambiguous, reasons = assess_ambiguity(goal, criteria)
    templates = _template_questions(reasons)
    job = runtime.store.get_job(job_id)
    if job is None or runtime._budget_dimension(job):
        return templates, "template"
    prompt = (
        "A coding mission objective is ambiguous (%s). Ask at most "
        "%d short clarifying questions whose answers would most "
        "change the plan. Reply with JSON only: "
        "{\"questions\": [\"...\", \"...\"]}. Objective: %s\n"
        "Targeted excerpts:\n%s" % (
            "; ".join(reasons), MAX_CLARIFICATION_QUESTIONS, goal,
            str(excerpts_text or "")[:3000]))
    request = {"messages": [{"role": "user", "content": prompt}],
               "max_tokens": 512, "temperature": 0.0,
               "kind": "clarify", "role": "reasoner",
               "complexity": "normal", "failures": 0,
               "has_private_data": bool(excerpts_text)}
    runtime.store.update_job(job_id,
                             calls=int(job.get("calls") or 0) + 1)
    try:
        result = runtime._call_provider(
            request, job_id, profile, disclosure)
    except Exception:
        return templates, "template"
    content = str((result.get("message") or {}).get("content") or "")
    questions = []
    try:
        parsed = json.loads(content[content.index("{"):
                                    content.rindex("}") + 1])
        raw = parsed.get("questions") or []
        for i, item in enumerate(raw[:MAX_CLARIFICATION_QUESTIONS]):
            text = str(item or "").strip()[:300]
            if text:
                questions.append({"id": "q%d" % (i + 1),
                                  "text": text})
    except Exception:
        questions = []
    if not questions:
        return templates, "template"
    return questions, "provider"


_CRITERION_TOKEN_RE = re.compile(
    r"\b(file|contains|notcontains|command|artifact|capability|"
    r"receipt)(:[^\s,;]+)?", re.I)


def criteria_from_answers(answers):
    """Extract explicit criterion syntax from clarification answers.

    Only operator-syntax criteria (file:path, contains:path:text,
    command:..., artifact:path, capability:name, receipt) fold
    into acceptance criteria; free-text answers shape the plan
    through the amended objective instead. Returns normalized
    criteria (known types only).
    """
    from . import verifier as _verifier
    found = []
    for text in (answers or {}).values():
        for match in _CRITERION_TOKEN_RE.finditer(str(text or "")):
            token = match.group(0)
            if token.lower() == "receipt":
                found.append("receipt")
            elif match.group(2):
                found.append(token)
    normalized = _verifier.normalize_criteria(found)
    return [c for c in normalized
            if c.get("type") in _verifier.CRITERION_TYPES]
