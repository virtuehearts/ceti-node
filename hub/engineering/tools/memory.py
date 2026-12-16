"""Memory recall + skills tools.

Recall searches this job's task memory and the verified-procedure
library (both durable in SQLite), and — when the CETI embedding
server is reachable — the long-term vector memory. When the
vector layer is unavailable the result says so honestly instead
of pretending recall happened.

Skills are operator-managed ``skills/<name>/SKILL.md`` files in
the workspace. They are guidance only: listing or loading a skill
can never widen policy (enforcement lives in policy.py).
"""
import os
import re

from .. import policy as _policy

MAX_SKILL_BYTES = 12000
MAX_SKILLS = 50


def _terms(query):
    return [t for t in re.findall(r"[a-z0-9]+", str(query).lower())
            if len(t) > 2][:12]


def memory_search(ctx, args):
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("memory_search needs a query")
    limit = max(1, min(int(args.get("limit") or 8), 25))
    terms = _terms(query)
    hits = []
    store = ctx.store
    if store is not None:
        for row in store.search_task_memory(ctx.job_id, query, limit=200):
            text = str(row.get("text") or "")
            score = sum(1 for t in terms if t in text.lower())
            if score:
                hits.append({"source": "task_memory", "score": score,
                             "kind": row.get("kind") or "",
                             "text": _policy.redact_text(text)[:600]})
        for proc in store.list_procedures(ctx.job_id):
            title = str(proc.get("title") or "")
            score = sum(1 for t in terms if t in title.lower())
            if score:
                hits.append({"source": "procedure", "score": score,
                             "kind": "verified_workflow",
                             "text": _policy.redact_text(title)[:600],
                             "steps": [s.get("tool") for s in
                                       (proc.get("steps") or [])]})
    vector_status = "unavailable"
    try:
        from ... import memory as _memory
        from ... import servers as _servers
        from ...identity import ensure_identity
        embedding = _servers.embed_text(query)
        if embedding:
            ident = ensure_identity(ctx.data_dir)
            conn = _memory.connect(ctx.data_dir)
            try:
                rows = _memory.search(conn, ident.hash, embedding,
                                      top_k=limit)
            finally:
                conn.close()
            vector_status = "searched"
            for row in rows or []:
                hits.append({"source": "vector_memory",
                             "score": row.get("score"),
                             "kind": row.get("source") or "",
                             "text": _policy.redact_text(
                                 str(row.get("text") or ""))[:600]})
    except Exception:
        vector_status = "unavailable"
    hits.sort(key=lambda h: -(h.get("score") or 0)
              if isinstance(h.get("score"), (int, float)) else 0)
    return {"ok": True, "query": query, "hits": hits[:limit],
            "vector_memory": vector_status,
            "detail": "task memory + verified procedures searched"
                      + ("; vector memory searched"
                         if vector_status == "searched" else
                         "; vector memory unavailable (no embedding "
                         "server reachable)")}


def _skill_dirs(workspace):
    base = os.path.join(workspace, "skills")
    if not os.path.isdir(base):
        return []
    out = []
    for entry in sorted(os.listdir(base))[:MAX_SKILLS]:
        full = os.path.join(base, entry)
        if os.path.isdir(full) and not os.path.islink(full):
            out.append((entry, full))
    return out


def list_skills(ctx, args):
    skills = []
    for name, full in _skill_dirs(ctx.workspace):
        path = os.path.join(full, "SKILL.md")
        entry = {"name": name, "has_skill_md": os.path.isfile(path)}
        if entry["has_skill_md"]:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    head = f.read(2000)
                m = re.search(r"^#\s+(.+)$", head, re.M)
                entry["title"] = (m.group(1).strip()[:200] if m else "")
                entry["bytes"] = os.path.getsize(path)
            except OSError:
                entry["has_skill_md"] = False
        skills.append(entry)
    return {"ok": True, "skills": skills,
            "detail": "skills are guidance only; they cannot widen "
                      "runtime permissions"}
