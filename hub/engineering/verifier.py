"""Independent acceptance verification.

A model summary is a claim. This module checks structured
criteria against the workspace, artifacts, receipts, and stored
approvals — never against model prose alone. Text-only criteria
require matching independent evidence (a file or a stored
evidence row); if no independent check can run, the task stays
reported/blocked, never verified_complete. Every check writes an
evidence row and a verification row.
"""
import hashlib
import os
import shlex

from . import executor as _executor
from . import policy as _policy

CRITERION_TYPES = ("file_exists", "file_contains", "file_not_contains",
                   "command_exit_zero", "artifact_exists", "artifact_hash",
                   "receipt_verified", "operator_approval", "manual",
                   "text_contains", "capability_present")


def normalize_criterion(criterion):
    """Normalize an operator/planner criterion to a structured dict.

    Dicts pass through (bounded copies of known fields). Strings use
    a small operator syntax so the console can express independent
    checks without JSON: ``file:path``, ``contains:path:text``,
    ``notcontains:path:text``, ``command:argv...``,
    ``artifact:path``, ``receipt``. Any other string becomes a
    text_contains criterion, which still needs independent evidence
    (a matching evidence file/row) — never model prose alone.
    Malformed values become an unknown-type criterion that fails
    verification instead of crashing it.
    """
    if isinstance(criterion, dict):
        out = {}
        for key in ("type", "path", "text", "sha256", "artifact_id",
                    "receipt_id", "idempotency_key", "approval_id",
                    "evidence_path", "capability"):
            if key in criterion and criterion[key] is not None:
                out[key] = str(criterion[key])[:1000]
        if isinstance(criterion.get("argv"), list):
            out["argv"] = [str(a)[:500] for a in criterion["argv"][:32]]
        if isinstance(criterion.get("timeout"), (int, float)):
            out["timeout"] = criterion["timeout"]
        if out.get("type") not in CRITERION_TYPES:
            out["type"] = str(out.get("type") or "unknown")[:64]
        return out
    if isinstance(criterion, str):
        text = criterion.strip()
        lowered = text.lower()
        if lowered.startswith("file:"):
            return {"type": "file_exists", "path": text[5:].strip()}
        if lowered.startswith("contains:"):
            rest = text[len("contains:"):]
            path, sep, needle = rest.partition(":")
            if sep:
                return {"type": "file_contains", "path": path.strip(),
                        "text": needle.strip()}
        if lowered.startswith("notcontains:"):
            rest = text[len("notcontains:"):]
            path, sep, needle = rest.partition(":")
            if sep:
                return {"type": "file_not_contains", "path": path.strip(),
                        "text": needle.strip()}
        if lowered.startswith("command:"):
            try:
                argv = shlex.split(text[len("command:"):].strip())
            except ValueError:
                argv = []
            return {"type": "command_exit_zero", "argv": argv}
        if lowered.startswith("artifact:"):
            return {"type": "artifact_exists", "path": text[9:].strip()}
        if lowered == "receipt":
            return {"type": "receipt_verified"}
        if lowered.startswith("capability:"):
            return {"type": "capability_present",
                    "capability": text[len("capability:"):].strip()}
        return {"type": "text_contains", "text": text[:1000]}
    return {"type": "unknown", "text": str(criterion)[:200]}


def normalize_criteria(criteria):
    return [normalize_criterion(c) for c in list(criteria or [])[:50]]


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _job_path_dirs(store, job_id, workspace):
    if store is not None and job_id:
        try:
            from . import capabilities as _capabilities
            return _capabilities.job_path_dirs(store, job_id)
        except Exception:
            return []
    return []


def _check_one(store, job_id, task_id, workspace, criterion, claim_text,
               data_dir):
    criterion = normalize_criterion(criterion)
    ctype = criterion.get("type") or ""
    if ctype == "file_exists":
        path = criterion.get("path") or ""
        try:
            full = _policy.confined_path(workspace, path, must_exist=True)
            ok = os.path.isfile(full)
            sha = _sha256_file(full) if ok else ""
            return ok, "file %s %s" % (path, "exists" if ok else "missing"), path, sha
        except (ValueError, OSError) as e:
            return False, "file_exists failed: %s" % e, path, ""
    if ctype in ("file_contains", "file_not_contains"):
        path = criterion.get("path") or ""
        needle = criterion.get("text") or ""
        try:
            full = _policy.confined_path(workspace, path, must_exist=True)
            with open(full, encoding="utf-8", errors="replace") as f:
                content = f.read()
            found = needle in content
            ok = found if ctype == "file_contains" else not found
            return ok, "%s %s %r" % (path, "contains" if found else "lacks", needle[:60]), \
                path, _sha256_file(full)
        except (ValueError, OSError) as e:
            return False, "%s failed: %s" % (ctype, e), path, ""
    if ctype == "capability_present":
        name = criterion.get("capability") or ""
        if not name:
            return False, "capability_present needs a capability name", "", ""
        from . import capabilities as _capabilities
        state = _capabilities.detect(
            name, workspace=workspace,
            path_dirs=_job_path_dirs(store, job_id, workspace))
        detail = "capability %s %s (version=%s path=%s source=%s)" % (
            name, "present" if state["present"] else "missing",
            state.get("version") or "unknown", state.get("path") or "-",
            state.get("source") or "-")
        sha = hashlib.sha256(detail.encode("utf-8")).hexdigest()
        return bool(state["present"]), detail, state.get("path") or "", sha
    if ctype == "command_exit_zero":
        argv = criterion.get("argv")
        if not isinstance(argv, list) or not argv:
            return False, "command_exit_zero needs an argv list", "", ""
        result = _executor.run_argv(
            [str(a) for a in argv], workspace,
            timeout=max(1, min(int(criterion.get("timeout") or 120), 1800)),
            path_dirs=_job_path_dirs(store, job_id, workspace))
        ok = result.get("exit_code") == 0
        detail = "exit=%s stdout=%s stderr=%s" % (
            result.get("exit_code"), (result.get("stdout") or "")[:300],
            (result.get("stderr") or "")[:300])
        sha = hashlib.sha256(detail.encode("utf-8")).hexdigest()
        return ok, detail, "", sha
    if ctype in ("artifact_exists", "artifact_hash"):
        path = criterion.get("path") or ""
        expected = criterion.get("sha256") or ""
        artifact_id = criterion.get("artifact_id") or ""
        if artifact_id and store is not None:
            for art in store.list_artifacts(job_id):
                if art["id"] == artifact_id:
                    path = art["path"]
                    expected = expected or art["sha256"]
                    break
        try:
            full = _policy.confined_path(workspace, path, must_exist=True)
            if not os.path.isfile(full):
                return False, "artifact missing: %s" % path, path, ""
            sha = _sha256_file(full)
            if ctype == "artifact_hash" or expected:
                ok = sha == expected
                return ok, "artifact %s hash %s" % (path, "matches" if ok else "mismatch"), path, sha
            return True, "artifact exists: %s" % path, path, sha
        except (ValueError, OSError) as e:
            return False, "artifact check failed: %s" % e, path, ""
    if ctype == "receipt_verified":
        if store is None or not data_dir:
            return False, "receipt verification needs a store and data_dir", "", ""
        from . import receipts as _receipts
        receipt_id = criterion.get("receipt_id") or None
        idem_key = criterion.get("idempotency_key") or None
        if receipt_id or idem_key:
            ok, detail = _receipts.verify_receipt(
                store, data_dir, receipt_id=receipt_id,
                idempotency_key=idem_key)
            return ok, detail, "", ""
        # Bare "receipt" criterion: the job's whole receipt chain
        # must verify against the regula ledger.
        summary = _receipts.verify_all(store, data_dir, job_id=job_id)
        if not summary["total"]:
            return False, "no receipts recorded for this job", "", ""
        if summary["failures"]:
            return False, "%d of %d receipts failed verification: %s" % (
                len(summary["failures"]), summary["total"],
                summary["failures"][0]["detail"]), "", ""
        return True, "all %d receipts verified against regula ledger" % \
            summary["total"], "", ""
    if ctype in ("operator_approval", "manual"):
        approval_id = criterion.get("approval_id") or ""
        if store is None or not approval_id:
            return False, "manual/approval criterion needs a stored operator approval", "", ""
        approval = store.get_approval(approval_id)
        if approval is None:
            return False, "approval not found", "", ""
        ok = approval["status"] in ("approved", "used")
        return ok, "operator approval status=%s" % approval["status"], "", ""
    if ctype == "text_contains":
        needle = criterion.get("text") or ""
        # Model prose alone can never satisfy a text criterion:
        # require a matching file or stored evidence row.
        evidence_path = criterion.get("evidence_path") or ""
        if evidence_path:
            try:
                full = _policy.confined_path(workspace, evidence_path,
                                             must_exist=True)
                with open(full, encoding="utf-8", errors="replace") as f:
                    found = needle in f.read()
                return found, "evidence file %s %s" % (
                    evidence_path, "contains text" if found else "lacks text"), \
                    evidence_path, _sha256_file(full)
            except (ValueError, OSError) as e:
                return False, "evidence file check failed: %s" % e, evidence_path, ""
        if store is not None:
            for ev in store.list_evidence(job_id, task_id or None):
                if needle and needle in (ev.get("detail") or ""):
                    return True, "matching evidence row %s" % ev["id"], ev.get("path", ""), ev.get("sha256", "")
        return False, "text criterion has no independent evidence (model prose alone is insufficient)", "", ""
    return False, "unknown criterion type: %r" % ctype, "", ""


def verify_criteria(store, job_id, workspace, criteria, task_id="",
                    claim_text="", data_dir=""):
    """Run all criteria. Verified only when at least one criterion
    exists and every criterion passes its independent check."""
    criteria = normalize_criteria(criteria)
    results = []
    if not criteria:
        return {"verified": False, "ok": False, "results": [],
                "reason": "no acceptance criteria: no independent check can run"}
    all_ok = True
    for criterion in criteria:
        ok, detail, path, sha = _check_one(
            store, job_id, task_id, workspace, criterion, claim_text, data_dir)
        evidence_id = ""
        if store is not None:
            evidence_id = store.add_evidence(
                job_id, "verification:%s" % (criterion.get("type") or ""),
                detail=_policy.redact_text(detail), path=path, sha256=sha,
                task_id=task_id, data={"criterion": criterion, "passed": ok})
            store.add_verification(job_id, criterion, ok,
                                   detail=_policy.redact_text(detail),
                                   evidence_id=evidence_id, task_id=task_id)
        results.append({"criterion": criterion, "passed": ok,
                        "detail": detail, "evidence_id": evidence_id,
                        "path": path, "sha256": sha})
        all_ok = all_ok and ok
    # "ok" mirrors "verified" so tool-outcome classification
    # treats a passing verification as success, not as a
    # negative result feeding diagnosis/escalation (found by
    # the cloud validation: a model whose verify_task passed
    # was told it had erred and looped re-verifying).
    return {"verified": all_ok, "ok": all_ok, "results": results,
            "reason": "all criteria passed" if all_ok else "one or more criteria failed"}
