"""Embedding assist: local vector memory wired into tool calling.

The CETI embedding server (EmbeddingGemma, OpenAI-compatible
``/v1/embeddings``) already powers long-term vector memory. This
module wires the same local embeddings into the code console's
tool loop:

- **Tool relevance gating** — rank tools against the task and
  present the top-k plus always-include core tools, so a small
  WORKER chooses from a short, relevant list instead of 31
  schemas. Capability context in the worker prompt is gated the
  same way (the planner's deterministic prerequisite steps are
  unchanged).
- **Verified-example retrieval** — verified procedures (already
  recorded after every verified task) are embedded and retrieved
  as compact few-shot guidance for similar tasks. Failed
  trajectories are embedded too and retrieved as labelled
  cautions.
- **Semantic code retrieval** — code chunks embedded at index
  time; targeted retrieval merges lexical hits (exact symbols
  stay first) with semantic recall inside the existing budget.
- **Predictive routing** (Phase 2) — task outcomes indexed by
  embedding; a k-NN estimator over verified outcomes predicts
  per-model success and advises routing (see
  ``SuccessEstimator``).

Everything here is fail-soft: embedding server down, slow, or
erroring means the console behaves exactly as it did before
(full tool set, lexical retrieval, no guidance), logged once
per cooldown window. Embedding assist is an enhancement, never
a dependency, and it is flag-controlled per job
(``embedding_assist`` in job config, default off).

Stdlib only. Vectors are float32 blobs in the engineering
SQLite store; cosine is pure Python (the corpora are small:
tens of tools, hundreds of procedures, hundreds of code
chunks per job).
"""
import hashlib
import json
import math
import os
import struct
import time
import urllib.request

from . import context as _context
from . import policy as _policy
from . import tools as _tools

DEFAULT_ENDPOINT = "http://127.0.0.1:11435/v1/embeddings"

# Tools the loop needs to orient, discover, edit, and verify.
# These are always presented, whatever the ranking says: a
# gating that hides the edit path on a fix task would cost more
# than the shorter list saves. Gating is presentational anyway
# (calls to gated-out tools still execute under policy), but
# the core keeps the common loop one step away.
CORE_TOOLS = ("verify_task", "tool_discovery", "list_files",
              "read_file", "search_code", "edit_file", "write_file")

DEFAULT_TOP_K = 8
DEFAULT_EXAMPLES = 3
GUIDANCE_CHAR_CAP = 1600
EXAMPLE_MIN_SIM = 0.30
FAILURE_MIN_SIM = 0.35
CAPABILITY_MIN_SIM = 0.22
MAX_CODE_CHUNKS_PER_JOB = 600
MAX_CHUNKS_PER_FILE = 20
CHUNK_WINDOW = 40
CHUNK_OVERLAP = 8


# ---- vector math -------------------------------------------------------

def pack_vector(vec):
    return struct.pack("<%df" % len(vec), *[float(v) for v in vec])


def unpack_vector(blob, dims):
    if not blob or not dims:
        return []
    return list(struct.unpack("<%df" % dims, blob[:4 * dims]))


def vector_norm(vec):
    return math.sqrt(sum(v * v for v in vec))


def cosine(a, b, norm_a=None, norm_b=None):
    if not a or not b or len(a) != len(b):
        return 0.0
    na = vector_norm(a) if norm_a is None else norm_a
    nb = vector_norm(b) if norm_b is None else norm_b
    if na <= 0 or nb <= 0:
        return 0.0
    dot = 0.0
    for x, y in zip(a, b):
        dot += x * y
    return dot / (na * nb)


def _text_hash(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


# ---- embedding client ---------------------------------------------------

class EmbeddingClient:
    """Fail-soft client for the local embedding server.

    ``embed`` returns a list of vectors or ``None`` on any
    failure. After a failure the client cools down (default
    60 s) so a down server costs one short timeout per window,
    not one per call. State is tracked for telemetry:
    ``ok`` / ``down`` / ``unknown``.
    """

    def __init__(self, endpoint=None, timeout=45, cooldown_s=60):
        # 45 s: a timed embedding POST took 17.4 s on a loaded
        # box (watchdog lesson 2026-11-07), and batch requests
        # under full contention exceeded 30 s while singles
        # succeeded (seed-bank smoke, 2026-12-13); a tighter
        # timeout would mark a slow-but-alive server down.
        self.endpoint = (endpoint
                         or os.environ.get("CETI_EMBEDDING_URL")
                         or DEFAULT_ENDPOINT)
        self.timeout = timeout
        self.cooldown_s = cooldown_s
        self._down_until = 0.0
        self._last_ok_at = 0.0
        self._last_error = ""
        self.calls = 0
        self.failures = 0
        self.dims = None

    def state(self):
        now = time.time()
        if now < self._down_until:
            return "down"
        if self._last_ok_at and now - self._last_ok_at < 300:
            return "ok"
        return "unknown"

    # Texts per request. A single 31-text batch timed out on a
    # contended box while single embeds succeeded; chunking
    # keeps each request well inside the timeout.
    BATCH_SIZE = 8

    def embed(self, texts):
        texts = [str(t)[:8000] for t in (texts or [])]
        if not texts:
            return []
        out = []
        for i in range(0, len(texts), self.BATCH_SIZE):
            vecs = self._embed_batch(texts[i:i + self.BATCH_SIZE])
            if vecs is None:
                return None
            out.extend(vecs)
        return out

    def _embed_batch(self, texts):
        now = time.time()
        if now < self._down_until:
            return None
        payload = json.dumps({"input": texts,
                              "model": "embeddinggemma"}).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint, data=payload,
            headers={"Content-Type": "application/json"})
        self.calls += 1
        try:
            with urllib.request.build_opener().open(
                    req, timeout=self.timeout) as resp:
                data = json.load(resp)
            rows = data.get("data") or []
            rows = sorted(rows, key=lambda r: r.get("index", 0))
            vecs = [r.get("embedding") for r in rows]
            if len(vecs) != len(texts) or any(
                    not isinstance(v, list) or not v for v in vecs):
                raise ValueError("embedding response shape mismatch")
            dims = len(vecs[0])
            if any(len(v) != dims for v in vecs):
                raise ValueError("embedding dims inconsistent")
            self.dims = dims
            self._last_ok_at = time.time()
            self._last_error = ""
            return [[float(x) for x in v] for v in vecs]
        except Exception as e:  # fail-soft by design
            self.failures += 1
            self._last_error = "%s: %s" % (type(e).__name__, str(e)[:200])
            self._down_until = time.time() + self.cooldown_s
            return None

    def embed_one(self, text):
        vecs = self.embed([text])
        return vecs[0] if vecs else None


# ---- assist engine -------------------------------------------------------

class AssistEngine:
    """Embedding-backed guidance for the tool loop.

    All methods fail soft: any embedding/store failure returns
    the "no assist" value (``None`` / ``""`` / lexical-only) and
    the caller proceeds exactly as before.
    """

    def __init__(self, store, client=None):
        self.store = store
        self.client = client or EmbeddingClient()
        self._tool_cache = {}   # name -> (vec, norm, schema_hash)
        self._warned_down = False

    # -- config ---------------------------------------------------------
    @staticmethod
    def enabled_for(job):
        cfg = (job or {}).get("config") or {}
        return bool(cfg.get("embedding_assist"))

    @staticmethod
    def top_k_for(job):
        cfg = (job or {}).get("config") or {}
        try:
            return max(3, min(31, int(cfg.get(
                "embedding_assist_top_k") or DEFAULT_TOP_K)))
        except (TypeError, ValueError):
            return DEFAULT_TOP_K

    # -- tools ----------------------------------------------------------
    def _tool_text(self, spec):
        args = ", ".join(sorted(spec.properties.keys()))
        return "%s: %s Arguments: %s." % (spec.name, spec.description,
                                          args or "none")

    def _schema_hash(self, spec):
        return hashlib.sha256(json.dumps(
            spec.schema(), sort_keys=True).encode("utf-8")).hexdigest()

    def ensure_tool_embeddings(self):
        """Embed tool texts, cached by schema hash.

        Returns True when every tool has a current vector.
        """
        try:
            missing = []
            for name, spec in _tools.REGISTRY.items():
                h = self._schema_hash(spec)
                cached = self._tool_cache.get(name)
                if cached and cached[2] == h:
                    continue
                row = self.store.get_embedding("tool", name)
                if row and row.get("text_hash") == h:
                    vec = unpack_vector(row["vector"], row["dims"])
                    self._tool_cache[name] = (vec, row["norm"], h)
                    continue
                missing.append((name, spec, h))
            if not missing:
                return True
            vecs = self.client.embed(
                [self._tool_text(spec) for _n, spec, _h in missing])
            if vecs is None:
                # Batch failed (timeout under contention is the
                # usual cause): fall back to single embeds,
                # which succeed where batches time out. The
                # batch failure armed the client cooldown, so
                # wait it out once first. Any stored vectors
                # persist, so a later call only retries what is
                # still missing.
                wait = getattr(self.client, "_down_until", 0) \
                    - time.time()
                if 0 < wait <= 120:
                    time.sleep(wait + 1)
                vecs = []
                for _n, spec, _h in missing:
                    vec = self.client.embed_one(
                        self._tool_text(spec))
                    if not vec:
                        return False
                    vecs.append(vec)
            for (name, _spec, h), vec in zip(missing, vecs):
                n = vector_norm(vec)
                self.store.upsert_embedding(
                    "tool", name, h, pack_vector(vec), n, len(vec),
                    meta={})
                self._tool_cache[name] = (vec, n, h)
            return True
        except Exception:
            return False

    def gate_tools(self, objective, step_context="", top_k=DEFAULT_TOP_K,
                   used_tools=()):
        """Rank tools for this task; return the presented set.

        Returns ``None`` when assist is unavailable (caller
        presents the full registry, exactly as today). On
        success returns a dict with ``schemas`` (presented, in
        registry order), ``presented``/``gated_out`` name lists,
        per-tool ``scores``, and ``server`` state. Gating is
        presentational: a call to a gated-out tool still
        executes under policy (the journal records it); the
        ranking guides, it does not forbid.
        """
        try:
            if not self.ensure_tool_embeddings():
                return None
            query = ("%s %s" % (objective or "", step_context or "")).strip()
            qvec = self.client.embed_one(query)
            if not qvec:
                return None
            qnorm = vector_norm(qvec)
            scores = {}
            for name, (vec, n, _h) in self._tool_cache.items():
                scores[name] = cosine(qvec, vec, qnorm, n)
            ranked = sorted(scores.items(), key=lambda kv: -kv[1])
            presented = set(CORE_TOOLS) | set(used_tools or ())
            for name, _score in ranked[:max(1, int(top_k))]:
                presented.add(name)
            schemas = []
            presented_names = []
            gated_out = []
            for name, spec in _tools.REGISTRY.items():
                if name in presented:
                    schemas.append(spec.schema())
                    presented_names.append(name)
                else:
                    gated_out.append(name)
            return {"schemas": schemas,
                    "presented": presented_names,
                    "gated_out": gated_out,
                    "scores": {k: round(v, 4)
                               for k, v in scores.items()},
                    "server": self.client.state()}
        except Exception:
            return None

    def gate_capabilities(self, objective, missing, descriptions):
        """Filter the missing-capability list shown to the model.

        ``descriptions`` maps capability name -> description.
        Returns ``(kept, dropped)`` or ``None`` when assist is
        unavailable (caller shows the full list, as today).
        Deterministic ensure steps are unaffected — this only
        gates the context text.
        """
        try:
            missing = list(missing or [])
            if not missing:
                return missing, []
            texts = ["%s: %s" % (name, descriptions.get(name, ""))
                     for name in missing]
            vecs = self.client.embed([objective or ""] + texts)
            if not vecs:
                return None
            qvec, cvecs = vecs[0], vecs[1:]
            qnorm = vector_norm(qvec)
            scored = [(name, cosine(qvec, v, qnorm, vector_norm(v)))
                      for name, v in zip(missing, cvecs)]
            kept = [n for n, s in scored if s >= CAPABILITY_MIN_SIM]
            if not kept:
                kept = [n for n, _s in sorted(
                    scored, key=lambda kv: -kv[1])[:3]]
            dropped = [n for n in missing if n not in kept]
            return kept, dropped
        except Exception:
            return None

    # -- procedures & failures -------------------------------------------
    def _procedure_text(self, proc):
        tools_seq = " -> ".join(
            str(s.get("tool") or "?") for s in (proc.get("steps") or []))
        return "Verified task: %s. Tools: %s" % (
            proc.get("title") or "", tools_seq or "none")

    def record_procedure(self, proc):
        """Embed one verified procedure. Fail-soft."""
        try:
            if not proc or not proc.get("id"):
                return False
            text = self._procedure_text(proc)
            vec = self.client.embed_one(text)
            if not vec:
                return False
            self.store.upsert_embedding(
                "procedure", proc["id"], _text_hash(text),
                pack_vector(vec), vector_norm(vec), len(vec),
                meta={"title": proc.get("title") or "",
                      "tools": [str(s.get("tool") or "?")
                                for s in (proc.get("steps") or [])],
                      "job_id": proc.get("job_id") or "",
                      "task_id": proc.get("task_id") or ""})
            return True
        except Exception:
            return False

    def record_failure_record(self, title, reason, tool_names,
                              job_id="", task_id="", model=""):
        """Embed one failed trajectory as a caution. Fail-soft."""
        try:
            ref = task_id or _text_hash("%s|%s|%s" % (
                job_id, title, reason))[:24]
            text = "Failed task: %s. Reason: %s. Tools: %s" % (
                title or "", reason or "",
                " -> ".join(tool_names or []) or "none")
            vec = self.client.embed_one(text)
            if not vec:
                return False
            self.store.upsert_embedding(
                "failure", ref, _text_hash(text),
                pack_vector(vec), vector_norm(vec), len(vec),
                job_id=job_id or "",
                meta={"title": title or "", "reason": reason or "",
                      "tools": list(tool_names or []),
                      "job_id": job_id, "task_id": task_id,
                      "model": model})
            return True
        except Exception:
            return False

    def backfill(self):
        """Embed procedures/failures that lack vectors.

        Returns counts. Fail-soft; safe to call repeatedly.
        """
        counts = {"procedures": 0, "failures": 0}
        try:
            have = {r["ref_key"]
                    for r in self.store.list_embeddings("procedure")}
            for proc in self.store.list_procedures():
                if proc["id"] not in have:
                    if self.record_procedure(proc):
                        counts["procedures"] += 1
            have_f = {r["ref_key"]
                      for r in self.store.list_embeddings("failure")}
            for job in self.store.list_jobs(limit=200):
                for task in self.store.list_tasks(job["id"]):
                    if task.get("kind"):
                        continue
                    if task.get("status") not in ("failed",
                                                  "budget_exhausted"):
                        continue
                    if task["id"] in have_f:
                        continue
                    full_job = self.store.get_job(job["id"]) or job
                    if full_job.get("status") == \
                            "budget_exhausted" and \
                            full_job.get("exhausted_dimension") \
                            == "retries":
                        # Provider transport death: the model
                        # never acted; not a failure caution.
                        continue
                    tools_seq = [
                        r["tool"] for r in self.store.journal_list(job["id"])
                        if r.get("task_id") == task["id"]]
                    reason = (task.get("result") or job.get("error")
                              or "task %s" % task.get("status"))
                    if self.record_failure_record(
                            task.get("title") or "", str(reason)[:300],
                            tools_seq, job_id=job["id"],
                            task_id=task["id"]):
                        counts["failures"] += 1
        except Exception:
            pass
        return counts

    def _search(self, kind, qvec, top_k, min_sim=0.0):
        qnorm = vector_norm(qvec)
        scored = []
        for row in self.store.list_embeddings(kind):
            vec = unpack_vector(row["vector"], row["dims"])
            sim = cosine(qvec, vec, qnorm, row["norm"])
            if sim >= min_sim:
                scored.append((sim, row))
        scored.sort(key=lambda kv: -kv[0])
        return scored[:max(1, int(top_k))]

    def retrieve_guidance(self, objective, n=DEFAULT_EXAMPLES,
                          char_cap=GUIDANCE_CHAR_CAP):
        """Verified examples + failure caution as guidance text.

        Returns ``(text, meta)``; ``text`` is ``""`` when
        nothing relevant is available. Guidance is labelled as
        prior-work guidance, never as evidence for this task.
        """
        meta = {"examples": 0, "caution": False, "server": "unknown",
                "example_sims": []}
        try:
            qvec = self.client.embed_one(objective or "")
            meta["server"] = self.client.state()
            if not qvec:
                return "", meta
            lines = []
            used = 0
            examples = self._search("procedure", qvec, n,
                                    min_sim=EXAMPLE_MIN_SIM)
            if examples:
                header = ("[embedding-assist: verified examples "
                          "from prior work — guidance only, not "
                          "evidence for this task]")
                lines.append(header)
                used += len(header)
                for sim, row in examples:
                    m = row.get("meta") or {}
                    line = ("Example (similarity %.2f): \"%s\" "
                            "verified with tools: %s." % (
                                sim, m.get("title") or "?",
                                " -> ".join(m.get("tools") or [])
                                or "none"))
                    if used + len(line) + 1 > char_cap:
                        break
                    lines.append(line)
                    used += len(line) + 1
                    meta["examples"] += 1
                    meta["example_sims"].append(round(sim, 3))
            failures = self._search("failure", qvec, 1,
                                    min_sim=FAILURE_MIN_SIM)
            if failures:
                sim, row = failures[0]
                m = row.get("meta") or {}
                line = ("[embedding-assist caution] A similar "
                        "attempt failed (similarity %.2f): \"%s\" "
                        "— %s. Tools tried: %s. Check before "
                        "repeating that path." % (
                            sim, m.get("title") or "?",
                            (m.get("reason") or "failed")[:200],
                            " -> ".join(m.get("tools") or [])
                            or "none"))
                if used + len(line) + 1 <= char_cap:
                    lines.append(line)
                    meta["caution"] = True
            return "\n".join(lines), meta
        except Exception:
            return "", meta

    # -- semantic code retrieval ------------------------------------------
    def _chunks_for_file(self, workspace, entry):
        path = entry["path"]
        try:
            full = _policy.confined_path(workspace, path,
                                         must_exist=True)
            with open(full, encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
        except (ValueError, OSError):
            return []
        if not lines:
            return []
        chunks = []
        symbols = entry.get("symbols") or []
        if symbols:
            for sym in symbols:
                line_no = int(sym.get("line") or 1)
                start = max(0, line_no - 4)
                end = min(len(lines), line_no + 26)
                text = "%s :: %s\n%s" % (
                    path, sym.get("name") or "",
                    "\n".join(lines[start:end]))
                chunks.append({"path": path, "start_line": start + 1,
                               "end_line": end,
                               "symbol": sym.get("name") or "",
                               "text": text})
                if len(chunks) >= MAX_CHUNKS_PER_FILE:
                    break
        else:
            start = 0
            while start < len(lines) and \
                    len(chunks) < MAX_CHUNKS_PER_FILE:
                end = min(len(lines), start + CHUNK_WINDOW)
                text = "%s\n%s" % (path, "\n".join(lines[start:end]))
                chunks.append({"path": path, "start_line": start + 1,
                               "end_line": end, "symbol": "",
                               "text": text})
                if end >= len(lines):
                    break
                start += CHUNK_WINDOW - CHUNK_OVERLAP
        return chunks

    def index_code_chunks(self, job_id, workspace):
        """Embed code chunks for a job's index. Fail-soft.

        Returns the number of chunks embedded (0 when the
        embedding server is unavailable).
        """
        try:
            entries = self.store.list_code_index(job_id)
            chunks = []
            for entry in entries:
                if len(chunks) >= MAX_CODE_CHUNKS_PER_JOB:
                    break
                chunks.extend(self._chunks_for_file(workspace, entry))
            chunks = chunks[:MAX_CODE_CHUNKS_PER_JOB]
            if not chunks:
                return 0
            vecs = self.client.embed([c["text"] for c in chunks])
            if not vecs:
                return 0
            self.store.delete_embeddings("code_chunk", job_id=job_id)
            for chunk, vec in zip(chunks, vecs):
                ref = "%s:%s:%d" % (job_id, chunk["path"],
                                    chunk["start_line"])
                self.store.upsert_embedding(
                    "code_chunk", ref, _text_hash(chunk["text"]),
                    pack_vector(vec), vector_norm(vec), len(vec),
                    job_id=job_id,
                    meta={"path": chunk["path"],
                          "start_line": chunk["start_line"],
                          "end_line": chunk["end_line"],
                          "symbol": chunk["symbol"]})
            return len(chunks)
        except Exception:
            return 0

    def semantic_excerpts(self, job_id, workspace, query,
                          max_excerpts=3, max_bytes=6000,
                          exclude=()):
        """Meaning-based excerpts in targeted_retrieval format."""
        try:
            qvec = self.client.embed_one(query or "")
            if not qvec:
                return []
            qnorm = vector_norm(qvec)
            excluded = set(exclude or ())
            scored = []
            for row in self.store.list_embeddings("code_chunk",
                                                  job_id=job_id):
                m = row.get("meta") or {}
                key = (m.get("path"), m.get("start_line"))
                if key in excluded:
                    continue
                vec = unpack_vector(row["vector"], row["dims"])
                sim = cosine(qvec, vec, qnorm, row["norm"])
                scored.append((sim, row))
            scored.sort(key=lambda kv: -kv[0])
            excerpts = []
            used = 0
            for sim, row in scored:
                if len(excerpts) >= max_excerpts or used >= max_bytes:
                    break
                if sim <= 0:
                    break
                m = row.get("meta") or {}
                try:
                    full = _policy.confined_path(
                        workspace, m["path"], must_exist=True)
                    with open(full, encoding="utf-8",
                              errors="ignore") as f:
                        lines = f.read().splitlines()
                except (ValueError, OSError, KeyError):
                    continue
                start = max(0, int(m.get("start_line") or 1) - 1)
                end = min(len(lines), int(m.get("end_line") or start))
                text = _policy.redact_text("\n".join(lines[start:end]))
                if not text:
                    continue
                if used + len(text.encode("utf-8")) > max_bytes:
                    text = text[:max(0, max_bytes - used)]
                excerpts.append({
                    "path": m["path"], "start_line": start + 1,
                    "end_line": end, "text": text,
                    "sha256": hashlib.sha256(
                        text.encode("utf-8")).hexdigest(),
                    "file_sha256": "",
                    "symbol": m.get("symbol") or "",
                    "semantic_similarity": round(sim, 3),
                })
                used += len(text.encode("utf-8"))
            return excerpts
        except Exception:
            return []

    def merged_retrieval(self, job_id, workspace, query,
                         max_excerpts=5, window=24, max_bytes=12000):
        """Lexical retrieval first; semantic fills the budget.

        Exact-symbol lexical hits keep their priority (the
        lexical scorer already ranks them first); semantic
        excerpts only fill slots/bytes the lexical pass left.
        """
        lexical = _context.targeted_retrieval(
            self.store, job_id, workspace, query,
            max_excerpts=max_excerpts, window=window,
            max_bytes=max_bytes)
        try:
            have = {(e["path"], e["start_line"])
                    for e in lexical.get("excerpts") or []}
            room = max_excerpts - len(have)
            bytes_left = max_bytes - int(
                lexical.get("retrieved_bytes") or 0)
            if room <= 0 or bytes_left <= 0:
                return lexical
            extra = self.semantic_excerpts(
                job_id, workspace, query, max_excerpts=room,
                max_bytes=bytes_left, exclude=have)
            if not extra:
                return lexical
            merged = dict(lexical)
            merged["excerpts"] = list(lexical.get("excerpts") or []) + extra
            merged["retrieved_bytes"] = int(
                lexical.get("retrieved_bytes") or 0) + sum(
                    len(e["text"].encode("utf-8")) for e in extra)
            merged["retrieved_files"] = len(
                {e["path"] for e in merged["excerpts"]})
            merged["semantic_excerpts"] = len(extra)
            return merged
        except Exception:
            return lexical

    # -- telemetry ---------------------------------------------------------
    def state(self, job_id=None):
        try:
            return {
                "server": self.client.state(),
                "endpoint": self.client.endpoint,
                "dims": self.client.dims,
                "tools_embedded": self.store.count_embeddings("tool"),
                "procedures_embedded":
                    self.store.count_embeddings("procedure"),
                "failures_embedded":
                    self.store.count_embeddings("failure"),
                "code_chunks": self.store.count_embeddings(
                    "code_chunk", job_id=job_id),
            }
        except Exception:
            return {"server": "unknown"}


def env_default_enabled():
    return str(os.environ.get("CETI_EMBEDDING_ASSIST") or "").lower() \
        in ("1", "true", "yes", "on")
