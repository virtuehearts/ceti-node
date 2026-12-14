"""Predictive routing: retrieval-based success estimation.

Phase 2 of the embedding-assist build (Jero, 2026-12-13 18:57:
"it can even predict what model would fail in a task and in
future we could make it pick a backup model with approval").

Design, deliberately simple and explainable:

- Every completed model task is embedded (goal + task text +
  complexity + criterion types + tools actually used) with its
  per-model verified outcome, in the same engineering embedding
  store the assist layer uses (kind ``outcome``).
- For an incoming task, the estimator retrieves the k most
  similar past tasks and estimates P(success | model) from
  their verified outcomes. The estimate always travels with
  its evidence: neighborhood size, per-model counts, and the
  similar tasks themselves.
- A sparse neighborhood yields low confidence, stated plainly,
  and routing falls back to today's reactive escalation.
- No learned model in v1: k-NN over verified outcomes is
  local, transparent, and improves with every job. A small
  learned calibrator is future work, to be built only if the
  calibration data justifies it.

Prediction advises routing only; the deterministic verifier
still decides completion. Nothing here routes anywhere by
itself — the runtime consumes the estimate under the
``predictive_routing`` flag (default OFF until measured), and
a cloud backup pick still needs operator approval through the
existing approval machinery plus the privacy and budget gates.

Fail-soft everywhere: no embedding server or no history means
"low confidence", never an error.
"""
import os

from . import embeddings as _emb

OUTCOME_KIND = "outcome"
DEFAULT_THRESHOLD = 0.4
K_NEIGHBORS = 12
# Cosine floor for neighborhood membership. EmbeddingGemma
# cosines for related short texts sit well above this; the
# floor mainly excludes unrelated tasks from the evidence.
MIN_SIM = 0.20
# Below this many neighbors the estimate is not trusted for
# routing (cold start behaves exactly like today).
MIN_NEIGHBORS = 6
# Per-model evidence needed before that model's estimate is
# treated as adequate for a routing decision.
MIN_MODEL_EVIDENCE = 3

SUCCESS_STATUSES = ("verified_complete",)
FAILURE_STATUSES = ("reported", "failed", "budget_exhausted")


def env_default_enabled():
    return os.environ.get("CETI_PREDICTIVE_ROUTING", "").strip(
        ).lower() in ("1", "true", "yes", "on")


class PredictiveEngine:
    """Outcome indexing + k-NN success estimation over the
    engineering embedding store."""

    def __init__(self, store, client=None):
        self.store = store
        self.client = client or _emb.EmbeddingClient()

    # ---- flags -----------------------------------------------------
    @staticmethod
    def enabled_for(job):
        config = (job or {}).get("config") or {}
        return bool(config.get("predictive_routing"))

    @staticmethod
    def threshold_for(job):
        config = (job or {}).get("config") or {}
        try:
            value = float(config.get("predictive_threshold"))
        except (TypeError, ValueError):
            return DEFAULT_THRESHOLD
        return min(0.95, max(0.05, value))

    # ---- outcome indexing -------------------------------------------
    @staticmethod
    def task_text(goal, task, tools=None, findings=None):
        """Canonical text embedded for both outcomes and queries.

        Query and outcome use the same construction; outcomes
        additionally carry the tools actually used, which the
        query cannot know yet — goal/title/description dominate
        the similarity either way.
        """
        task = task or {}
        criteria_types = sorted({
            str(c.get("type") or "")
            for c in (task.get("criteria") or [])
            if isinstance(c, dict) and c.get("type")})
        parts = [
            str(goal or ""),
            str(task.get("title") or ""),
            str(task.get("description") or ""),
            "complexity: %s" % (task.get("complexity") or "normal"),
        ]
        if criteria_types:
            parts.append("criteria: %s" % ", ".join(criteria_types))
        if tools:
            parts.append("tools: %s" % ", ".join(
                sorted({str(t) for t in tools})))
        if findings:
            parts.append("findings: %s" % str(findings)[:400])
        return ". ".join(p for p in parts if p).strip()

    def record_outcome(self, job, task, success, model,
                       provider="", reason="", tokens=None,
                       findings=None):
        """Embed one completed task with its verified outcome.

        Returns True when stored. Deterministic setup tasks
        (``kind`` set) are harness mechanics, not model
        outcomes, and are skipped — the same rule procedure
        recording uses.
        """
        task = task or {}
        if task.get("kind"):
            return False
        if not model:
            return False
        job_id = (job or {}).get("id") or task.get("job_id") or ""
        tools = []
        try:
            tools = [r["tool"] for r in
                     self.store.journal_list(job_id)
                     if r.get("task_id") == task.get("id")]
        except Exception:
            tools = []
        text = self.task_text((job or {}).get("goal") or "", task,
                              tools=tools, findings=findings)
        vec = self.client.embed_one(text)
        if not vec:
            return False
        meta = {
            "model": str(model),
            "provider": str(provider or ""),
            "success": bool(success),
            "status": "verified_complete" if success else "failed",
            "reason": str(reason or "")[:300],
            "title": str(task.get("title") or "")[:200],
            "goal": str((job or {}).get("goal") or "")[:200],
            "tools": sorted({str(t) for t in tools}),
            "complexity": str(task.get("complexity") or "normal"),
            "tokens": tokens,
            "job_id": job_id,
            "task_id": task.get("id") or "",
        }
        self.store.upsert_embedding(
            OUTCOME_KIND, task.get("id") or "", _emb._text_hash(text),
            _emb.pack_vector(vec), _emb.vector_norm(vec), len(vec),
            job_id=job_id, meta=meta)
        return True

    def _task_model(self, job_id, task_id):
        """(model, provider, total_tokens) that did a task's
        work: the most frequent model among its usage rows."""
        usage_for_task = getattr(self.store, "usage_for_task", None)
        rows = []
        if callable(usage_for_task):
            try:
                rows = usage_for_task(job_id, task_id) or []
            except Exception:
                rows = []
        if not rows:
            return "", "", None
        counts = {}
        tokens = 0
        for row in rows:
            model = row.get("model") or ""
            if model:
                counts[model] = counts.get(model, 0) + 1
            total = row.get("total_tokens")
            if isinstance(total, int):
                tokens += total
        if not counts:
            return "", "", None
        model = max(counts.items(), key=lambda kv: kv[1])[0]
        provider = ""
        for row in rows:
            if (row.get("model") or "") == model:
                provider = row.get("provider") or ""
                break
        return model, provider, (tokens or None)

    def backfill_outcomes(self, limit_jobs=200):
        """Index terminal tasks from existing jobs.

        Idempotent: a task whose stored outcome hash matches
        its current text is left alone. Returns counts.
        """
        counts = {"indexed": 0, "skipped": 0, "existing": 0}
        try:
            jobs = self.store.list_jobs(limit=limit_jobs) or []
        except Exception:
            return counts
        for job in jobs:
            job_id = job.get("id") or ""
            if not job_id:
                continue
            full_job = self.store.get_job(job_id) or job
            try:
                tasks = self.store.list_tasks(job_id) or []
            except Exception:
                continue
            for task in tasks:
                status = task.get("status") or ""
                if task.get("kind"):
                    counts["skipped"] += 1
                    continue
                if status in SUCCESS_STATUSES:
                    success = True
                elif status in FAILURE_STATUSES:
                    success = False
                else:
                    counts["skipped"] += 1
                    continue
                if not success and \
                        full_job.get("status") == \
                        "budget_exhausted" and \
                        full_job.get("exhausted_dimension") == \
                        "retries":
                    # Provider transport death, not a model
                    # outcome: never index it as a failure.
                    counts["skipped"] += 1
                    continue
                model, provider, tokens = self._task_model(
                    job_id, task.get("id") or "")
                if not model:
                    counts["skipped"] += 1
                    continue
                existing = self.store.get_embedding(
                    OUTCOME_KIND, task.get("id") or "", job_id=job_id)
                tools = []
                try:
                    tools = [r["tool"] for r in
                             self.store.journal_list(job_id)
                             if r.get("task_id") == task.get("id")]
                except Exception:
                    tools = []
                text = self.task_text(full_job.get("goal") or "",
                                      task, tools=tools)
                if existing and existing.get("text_hash") == \
                        _emb._text_hash(text):
                    counts["existing"] += 1
                    continue
                reason = "" if success else (
                    full_job.get("error") or status)
                if self.record_outcome(
                        full_job, task, success, model,
                        provider=provider, reason=reason,
                        tokens=tokens):
                    counts["indexed"] += 1
                else:
                    counts["skipped"] += 1
        return counts

    # ---- estimation ---------------------------------------------------
    def predict(self, goal, task, k=K_NEIGHBORS, min_sim=MIN_SIM,
                findings=None):
        """k-NN success estimate with evidence.

        Returns {server, neighbor_count, neighbors, per_model,
        confident}. ``per_model[model]`` is {n, successes, p}
        with p None when evidence is below MIN_MODEL_EVIDENCE.
        ``confident`` requires at least MIN_NEIGHBORS neighbors
        above the similarity floor.
        """
        text = self.task_text(goal, task, findings=findings)
        qvec = self.client.embed_one(text)
        if not qvec:
            return {"server": self.client.state(),
                    "neighbor_count": 0, "neighbors": [],
                    "per_model": {}, "confident": False,
                    "reason": "embedding server unavailable"}
        qnorm = _emb.vector_norm(qvec)
        scored = []
        for row in self.store.list_embeddings(OUTCOME_KIND):
            meta = row.get("meta") or {}
            if row.get("dims") != len(qvec):
                continue
            vec = _emb.unpack_vector(row.get("vector") or b"",
                                     row.get("dims") or 0)
            sim = _emb.cosine(qvec, vec, norm_a=qnorm,
                              norm_b=row.get("norm"))
            if sim >= min_sim:
                scored.append((sim, meta))
        scored.sort(key=lambda item: -item[0])
        neighbors = scored[:max(1, int(k))]
        per_model = {}
        evidence = []
        for sim, meta in neighbors:
            model = str(meta.get("model") or "")
            entry = per_model.setdefault(
                model, {"n": 0, "successes": 0, "p": None})
            entry["n"] += 1
            if meta.get("success"):
                entry["successes"] += 1
            evidence.append({
                "title": str(meta.get("title") or "")[:120],
                "model": model,
                "success": bool(meta.get("success")),
                "sim": round(float(sim), 3),
                "reason": str(meta.get("reason") or "")[:160],
            })
        for entry in per_model.values():
            if entry["n"] >= MIN_MODEL_EVIDENCE:
                entry["p"] = round(
                    entry["successes"] / entry["n"], 3)
        confident = len(neighbors) >= MIN_NEIGHBORS
        return {
            "server": self.client.state(),
            "neighbor_count": len(neighbors),
            "neighbors": evidence,
            "per_model": per_model,
            "confident": confident,
            "reason": ("" if confident else
                       "sparse neighborhood (%d neighbors, need %d)"
                       % (len(neighbors), MIN_NEIGHBORS)),
        }

    @staticmethod
    def estimate_for(prediction, model):
        """(p, n) for one model; p None when evidence is thin."""
        entry = ((prediction or {}).get("per_model") or {}).get(
            str(model or ""))
        if not entry:
            return None, 0
        return entry.get("p"), int(entry.get("n") or 0)

    @staticmethod
    def evidence_text(prediction, models=None):
        """One-line human summary, e.g. '7 of 9 similar tasks
        failed on worker-1b; 8 of 9 succeeded on reasoner-3b'."""
        per_model = (prediction or {}).get("per_model") or {}
        names = list(models) if models else sorted(per_model)
        parts = []
        for model in names:
            entry = per_model.get(str(model))
            if not entry or not entry.get("n"):
                continue
            n = entry["n"]
            s = entry["successes"]
            if s * 2 >= n:
                parts.append("%d of %d similar tasks succeeded on %s"
                             % (s, n, model))
            else:
                parts.append("%d of %d similar tasks failed on %s"
                             % (n - s, n, model))
        if not parts:
            return "no similar verified tasks on record"
        return "; ".join(parts)

    def state(self):
        try:
            outcomes = self.store.count_embeddings(OUTCOME_KIND)
        except Exception:
            outcomes = 0
        return {"server": self.client.state(),
                "outcomes_indexed": outcomes}
