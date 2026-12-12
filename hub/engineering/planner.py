"""Objective -> task graph.

Planning asks the provider for a JSON task graph; any failure
(malformed JSON, invalid dependencies, provider error) falls back
deterministically to a single task. Job-level acceptance criteria
are attached to the final task when the plan carries none, so
verification always has an independent check to run when the
operator supplied one.
"""
import json
import re


def _extract_json(text):
    if not text:
        return None
    text = str(text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _validate_plan(raw):
    if not isinstance(raw, dict):
        return None
    tasks = raw.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return None
    ids = []
    out = []
    for i, task in enumerate(tasks[:12]):
        if not isinstance(task, dict):
            return None
        title = str(task.get("title") or "").strip()
        if not title:
            return None
        task_id = str(task.get("id") or "task-%d" % (i + 1))
        depends = task.get("depends_on") or []
        if not isinstance(depends, list):
            return None
        depends = [str(d) for d in depends]
        if any(d not in ids for d in depends):
            return None
        criteria = task.get("acceptance_criteria") or task.get("criteria") or []
        if not isinstance(criteria, list):
            criteria = []
        from .verifier import normalize_criteria
        criteria = normalize_criteria(criteria)
        out.append({"id": task_id, "title": title[:300],
                    "description": str(task.get("description") or "")[:2000],
                    "depends_on": depends, "criteria": criteria,
                    "complexity": str(task.get("complexity") or "normal")})
        ids.append(task_id)
    return out


def fallback_plan(goal, criteria=None):
    from .verifier import normalize_criteria
    return [{"id": "task-1", "title": str(goal)[:300] or "Complete the objective",
             "description": str(goal), "depends_on": [],
             "criteria": normalize_criteria(criteria), "complexity": "normal"}]


def plan_objective(goal, provider_complete=None, excerpts_text="",
                   criteria=None):
    """Return (tasks, source) where source is 'provider'/'fallback'."""
    if provider_complete is not None:
        prompt = (
            "Plan this objective as a JSON task graph. Reply with JSON "
            "only: {\"tasks\": [{\"id\": \"task-1\", \"title\": \"...\", "
            "\"description\": \"...\", \"depends_on\": [], "
            "\"acceptance_criteria\": [{\"type\": \"file_contains\", "
            "\"path\": \"...\", \"text\": \"...\"}], \"complexity\": "
            "\"normal\"}]}. Dependencies must reference earlier task ids. "
            "Objective: %s\nTargeted excerpts:\n%s" % (goal, excerpts_text[:4000]))
        try:
            result = provider_complete({
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 1024, "temperature": 0.0,
                "has_private_data": bool(excerpts_text),
                "complexity": "normal", "failures": 0})
            message = result.get("message") if isinstance(result, dict) else None
            content = (message or {}).get("content") if message else None
            tasks = _validate_plan(_extract_json(content))
            if tasks:
                if criteria and not any(t["criteria"] for t in tasks):
                    from .verifier import normalize_criteria
                    tasks[-1]["criteria"] = normalize_criteria(criteria)
                return tasks, "provider"
        except Exception:
            pass
    return fallback_plan(goal, criteria), "fallback"


def topological_order(tasks):
    """Tasks in dependency order; raises ValueError on a cycle."""
    by_id = {}
    for task in tasks:
        by_id[task["id"]] = task
    ordered = []
    seen = set()
    visiting = set()

    def visit(task):
        tid = task["id"]
        if tid in seen:
            return
        if tid in visiting:
            raise ValueError("task dependency cycle at %s" % tid)
        visiting.add(tid)
        for dep in task.get("depends_on") or []:
            if dep not in by_id:
                raise ValueError("unknown task dependency: %s" % dep)
            visit(by_id[dep])
        visiting.discard(tid)
        seen.add(tid)
        ordered.append(task)

    for task in tasks:
        visit(task)
    return ordered
