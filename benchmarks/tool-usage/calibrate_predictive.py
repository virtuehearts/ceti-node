#!/usr/bin/env python3
"""Predictive-routing calibration from accumulated verified outcomes.

Leave-one-out (LOO) and leave-one-task-out (LOTO) evaluation of the
k-NN success estimator in hub/engineering/predictive.py, using the
same constants (K=12, MIN_SIM=0.20, MIN_MODEL_EVIDENCE=3,
MIN_NEIGHBORS=6). Outcomes come from the assist A/B run stores
(terminal task statuses) plus the Gemma suite results. Analysis
only: embeddings via the local server on :11435, no model server.

Writes results/predictive-calibration.json and .md next to this file's
results dir. Prints only aggregates.
"""
import glob
import json
import math
import os
import sqlite3
import struct
import urllib.request

K, MIN_SIM, MIN_EVID, MIN_NB = 12, 0.20, 3, 6
ROUTE_P = 0.4
HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(HERE, "results")
EMB_URL = "http://127.0.0.1:11435/v1/embeddings"
TERMINAL_FAIL = {"budget_exhausted", "failed", "cancelled", "interrupted"}


def embed(texts):
    out = []
    for i in range(0, len(texts), 16):
        body = json.dumps({"input": texts[i:i + 16],
                           "model": "embeddinggemma"}).encode()
        req = urllib.request.Request(
            EMB_URL, data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.load(r)
        out.extend(d["embedding"] for d in
                   sorted(data["data"], key=lambda d: d["index"]))
    return out


def norm(v):
    return math.sqrt(sum(x * x for x in v)) or 1.0


def load_store_outcomes():
    rows = []
    for db in sorted(glob.glob(os.path.join(
            RESULTS, "runs", "*", "off", "jobs.db"))):
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        try:
            jobs = {r["id"]: dict(r) for r in con.execute(
                "select id, goal from jobs")}
            models = {}
            for r in con.execute(
                    "select job_id, model from usage"):
                models[r["job_id"]] = r["model"]
            for t in con.execute(
                    "select job_id, title, description, status "
                    "from tasks"):
                st = t["status"]
                if st != "verified_complete" and st not in TERMINAL_FAIL:
                    continue
                job = jobs.get(t["job_id"]) or {}
                goal = (job.get("goal") or "")[:200]
                text = (goal + " | " + (t["title"] or "") + " | " +
                        (t["description"] or ""))[:600]
                rows.append({
                    "text": text,
                    "group": goal[:120],
                    "model": os.path.basename(
                        models.get(t["job_id"]) or "unknown"),
                    "success": st == "verified_complete",
                    "source": os.path.basename(
                        os.path.dirname(os.path.dirname(db))),
                })
        except sqlite3.Error:
            pass
        con.close()
    return rows


def load_gemma_outcomes():
    path = os.path.join(RESULTS, "gemma-3-4b-it-full.json")
    if not os.path.exists(path):
        return []
    d = json.load(open(path))
    tasks = d.get("tasks") or d.get("results") or []
    rows = []
    for t in tasks:
        if not isinstance(t, dict) or t.get("invalid"):
            continue
        rows.append({
            "text": (t.get("objective") or t.get("task") or "")[:600],
            "group": "gemma:" + str(t.get("task") or t.get("id")),
            "model": "gemma-3-4b-it",
            "success": bool(t.get("passed")),
            "source": "gemma-suite",
        })
    return rows


def predict(i, rows, vecs, norms, exclude_group=False):
    scored = []
    for j, r in enumerate(rows):
        if j == i:
            continue
        if exclude_group and r["group"] == rows[i]["group"]:
            continue
        sim = sum(a * b for a, b in zip(vecs[i], vecs[j])) / (
            norms[i] * norms[j])
        if sim >= MIN_SIM:
            scored.append((sim, r))
    scored.sort(key=lambda x: -x[0])
    nb = scored[:K]
    per = {}
    for sim, r in nb:
        e = per.setdefault(r["model"], {"n": 0, "s": 0})
        e["n"] += 1
        e["s"] += 1 if r["success"] else 0
    mine = per.get(rows[i]["model"]) or {"n": 0, "s": 0}
    p = (mine["s"] / mine["n"]) if mine["n"] >= MIN_EVID else None
    return {"p": p, "n_model": mine["n"], "neighbors": len(nb),
            "confident": len(nb) >= MIN_NB}


def summarize(preds, rows):
    cov = [p for p in preds if p["p"] is not None]
    buckets = {}
    for p, r in zip(preds, rows):
        if p["p"] is None:
            continue
        b = min(3, int(p["p"] * 4))
        e = buckets.setdefault(b, {"n": 0, "succ": 0})
        e["n"] += 1
        e["succ"] += 1 if r["success"] else 0
    hits = sum(1 for p, r in zip(preds, rows)
               if p["p"] is not None and
               (p["p"] >= 0.5) == r["success"])
    brier = (sum((p["p"] - (1.0 if r["success"] else 0.0)) ** 2
                 for p, r in zip(preds, rows) if p["p"] is not None)
             / len(cov)) if cov else None
    routed = [(p, r) for p, r in zip(preds, rows)
              if p["p"] is not None and p["confident"]
              and p["p"] < ROUTE_P]
    kept = [(p, r) for p, r in zip(preds, rows)
            if p["p"] is not None and p["confident"]
            and p["p"] >= ROUTE_P]
    return {
        "outcomes": len(rows),
        "covered": len(cov),
        "coverage": round(len(cov) / len(rows), 3) if rows else 0,
        "confident": sum(1 for p in preds if p["confident"]),
        "mean_neighbors": round(
            sum(p["neighbors"] for p in preds) / len(preds), 2)
        if preds else 0,
        "buckets": {str(b): {"n": e["n"],
                             "actual": round(e["succ"] / e["n"], 3)}
                    for b, e in sorted(buckets.items())},
        "hit_rate": round(hits / len(cov), 3) if cov else None,
        "brier": round(brier, 4) if brier is not None else None,
        "route_away": {"n": len(routed),
                       "actual_fail_rate": round(
                           sum(1 for _, r in routed
                               if not r["success"]) / len(routed), 3)
                       if routed else None},
        "keep": {"n": len(kept),
                 "actual_success_rate": round(
                     sum(1 for _, r in kept if r["success"])
                     / len(kept), 3) if kept else None},
    }


def main():
    rows = load_store_outcomes() + load_gemma_outcomes()
    vecs = embed([r["text"] for r in rows])
    norms = [norm(v) for v in vecs]
    per_model = {}
    for r in rows:
        e = per_model.setdefault(r["model"], {"n": 0, "s": 0})
        e["n"] += 1
        e["s"] += 1 if r["success"] else 0
    loo = [predict(i, rows, vecs, norms) for i in range(len(rows))]
    loto = [predict(i, rows, vecs, norms, exclude_group=True)
            for i in range(len(rows))]
    result = {
        "constants": {"k": K, "min_sim": MIN_SIM,
                      "min_model_evidence": MIN_EVID,
                      "min_neighbors": MIN_NB, "route_p": ROUTE_P},
        "per_model": per_model,
        "distinct_groups": len({r["group"] for r in rows}),
        "loo": summarize(loo, rows),
        "loto": summarize(loto, rows),
    }
    with open(os.path.join(RESULTS, "predictive-calibration.json"),
              "w") as f:
        json.dump(result, f, indent=2)
    md = ["# Predictive-routing calibration", "",
          "Outcomes: %d terminal task outcomes, %d distinct task "
          "groups." % (len(rows), result["distinct_groups"]),
          "Per model: " + ", ".join(
              "%s %d (%d ok)" % (m, e["n"], e["s"])
              for m, e in sorted(per_model.items())), ""]
    for name in ("loo", "loto"):
        s = result[name]
        md += ["## %s" % name.upper(),
               "- coverage: %d/%d (%.3f), confident: %d, mean "
               "neighbors: %.2f" % (s["covered"], s["outcomes"],
                                    s["coverage"], s["confident"],
                                    s["mean_neighbors"]),
               "- hit rate: %s, Brier: %s" % (s["hit_rate"],
                                              s["brier"]),
               "- buckets (predicted range -> actual success): " +
               ", ".join("[%s] n=%d actual=%.3f" % (b, e["n"],
                         e["actual"])
                         for b, e in s["buckets"].items()),
               "- route-away (confident, p<0.4): n=%d, actual fail "
               "rate %s" % (s["route_away"]["n"],
                            s["route_away"]["actual_fail_rate"]),
               "- keep (confident, p>=0.4): n=%d, actual success "
               "rate %s" % (s["keep"]["n"],
                            s["keep"]["actual_success_rate"]), ""]
    md += ["LOO lets near-duplicate outcomes (same suite task, other "
           "runs) predict each other; LOTO excludes the whole task "
           "group and is the honest generalization estimate. "
           "Calibration is meaningful only with volume across task "
           "shapes and models; see the counts above."]
    with open(os.path.join(RESULTS, "predictive-calibration.md"),
              "w") as f:
        f.write("\n".join(md) + "\n")
    print(json.dumps(result, indent=1)[:1800])


if __name__ == "__main__":
    main()
