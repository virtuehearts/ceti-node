"""REGULA_CORE signed receipts for engineering actions.

Each receipt payload (job/task/step, agent identity, provider/
model, tool, policy/approval, timestamps, exit status, artifact
and evidence hashes) is hashed and appended to the regula ledger
through ``hub.regula.append``; the ledger event carries the
prev_hash chain pointer and the node signature. A serialized
writer + unique idempotency key prevents duplicate successful
receipts. Verification recomputes the payload hash, re-verifies
the whole ledger chain/signatures, and matches the stored event —
tampering in either the database or the ledger is detected.

Claims, evidence, and verified state stay distinct: a receipt
records what ran; only ``verifier`` success marks completion.
"""
import hashlib
import json
import os
import threading
import time

from . import policy as _policy

_lock = threading.Lock()


def _canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def issue_receipt(store, data_dir, job_id, idempotency_key, tool="",
                  task_id="", step=0, provider="", model="",
                  policy_decision=None, approval_id="", exit_status="ok",
                  artifact_hashes=None, evidence_hashes=None, detail=""):
    """Issue (or return the existing) signed receipt.

    Duplicate idempotency keys return the original receipt without
    appending a second ledger event.
    """
    existing = store.get_receipt(idempotency_key=idempotency_key)
    if existing is not None:
        return existing, False
    from .. import regula
    with _lock:
        existing = store.get_receipt(idempotency_key=idempotency_key)
        if existing is not None:
            return existing, False
        node_id = regula.node_id(data_dir)
        payload = {
            "kind": "engineering_receipt",
            "job_id": job_id, "task_id": task_id, "step": int(step),
            "agent_identity": node_id,
            "provider": provider, "model": model, "tool": tool,
            "policy": _policy.redact_value(policy_decision or {}),
            "approval_id": approval_id,
            "exit_status": str(exit_status),
            "artifact_hashes": sorted(artifact_hashes or []),
            "evidence_hashes": sorted(evidence_hashes or []),
            "detail": _policy.redact_text(str(detail)[:1000]),
            "idempotency_key": idempotency_key,
            "created_at": time.time(),
        }
        raw = _canonical(payload).encode("utf-8")
        payload_sha = hashlib.sha256(raw).hexdigest()
        event = regula.append(
            data_dir, "engineering_receipt",
            "engineering/%s/%s" % (job_id, idempotency_key),
            payload_sha, len(raw),
            _policy.redact_text("%s %s" % (tool, exit_status))[:200])
        receipt, created = store.add_receipt(
            job_id, idempotency_key, payload, payload_sha,
            ledger_event_hash=event.get("event_hash", ""),
            ledger_prev_hash=event.get("prev_hash", ""),
            ledger_signature=event.get("signature", ""),
            ledger_index=event.get("index"),
            node_id=event.get("node_id", node_id), task_id=task_id)
        # Durable receipt file under receipts/<job-id>/.
        try:
            folder = os.path.join(store.receipts_dir, job_id)
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, idempotency_key + ".json")
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"payload": payload,
                               "payload_sha256": payload_sha,
                               "ledger_event": event}, f, indent=2,
                              sort_keys=True)
        except OSError:
            pass
        store.add_event(job_id, "receipt_issued", tool, task_id=task_id,
                        data={"receipt_id": receipt["id"],
                              "idempotency_key": idempotency_key,
                              "event_hash": event.get("event_hash", "")})
        return receipt, created


def _verify_receipt_against(store, receipt, ledger_ok,
                            ledger_error, events_by_hash):
    """One receipt against a pre-verified ledger snapshot.

    Failure details and check order match the original
    per-receipt verification exactly; only the ledger work
    (full chain re-hash + load) is shared across receipts.
    """
    try:
        payload = json.loads(receipt["payload_json"])
    except Exception:
        store.set_receipt_verified(receipt["id"], False)
        return False, "receipt payload is not valid JSON"
    recomputed = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    if recomputed != receipt["payload_sha256"]:
        store.set_receipt_verified(receipt["id"], False)
        return False, "receipt payload hash mismatch (database tampering)"
    if not ledger_ok:
        store.set_receipt_verified(receipt["id"], False)
        return False, "regula ledger verification failed: %s" % ledger_error
    match = events_by_hash.get(receipt["ledger_event_hash"])
    if match is None:
        store.set_receipt_verified(receipt["id"], False)
        return False, "ledger event for receipt not found"
    if match.get("sha256") != receipt["payload_sha256"]:
        store.set_receipt_verified(receipt["id"], False)
        return False, "ledger event hash does not match receipt payload"
    if match.get("prev_hash") != receipt["ledger_prev_hash"]:
        store.set_receipt_verified(receipt["id"], False)
        return False, "ledger prev_hash mismatch"
    if match.get("signature") != receipt["ledger_signature"]:
        store.set_receipt_verified(receipt["id"], False)
        return False, "ledger signature mismatch"
    store.set_receipt_verified(receipt["id"], True)
    return True, "receipt verified against regula ledger"


def _ledger_snapshot(data_dir):
    """Verify the regula chain once; index events by hash.

    Returns (ok, height, error, events_by_hash). Height rides
    along so callers never re-verify the chain just to learn it.
    """
    from .. import regula
    ok, height, error = regula.verify(data_dir)
    events_by_hash = {}
    if ok:
        for event in regula._load(data_dir):
            events_by_hash[event.get("event_hash")] = event
    return ok, height, error, events_by_hash


def verify_receipt(store, data_dir, receipt_id=None, idempotency_key=None):
    """Verify one stored receipt against the regula ledger."""
    receipt = store.get_receipt(receipt_id=receipt_id,
                                idempotency_key=idempotency_key)
    if receipt is None:
        return False, "receipt not found"
    ok, _height, error, events_by_hash = _ledger_snapshot(data_dir)
    return _verify_receipt_against(store, receipt, ok, error,
                                   events_by_hash)


def verify_all(store, data_dir, job_id=None):
    """Verify every receipt for a job (or all jobs).

    The ledger chain is verified and loaded ONCE for the whole
    batch. The previous implementation re-verified the entire
    chain per receipt (O(receipts x chain)), which made
    /verify take tens of seconds on receipt-rich jobs.

    The result carries the ledger verdict (ok/height/error)
    from that same snapshot, so callers reporting chain height
    do not pay a second full-chain verification.
    """
    ok, height, error, events_by_hash = _ledger_snapshot(data_dir)
    ledger = {"ok": bool(ok), "height": height, "error": error or ""}
    receipts = store.list_receipts(job_id)
    if not receipts:
        return {"total": 0, "verified": 0, "rate": None,
                "failures": [], "ledger": ledger}
    verified = 0
    failures = []
    for receipt in receipts:
        good, detail = _verify_receipt_against(
            store, receipt, ok, error, events_by_hash)
        if good:
            verified += 1
        else:
            failures.append({"receipt_id": receipt["id"], "detail": detail})
    total = len(receipts)
    return {"total": total, "verified": verified,
            "rate": (verified / total) if total else None,
            "failures": failures, "ledger": ledger}
