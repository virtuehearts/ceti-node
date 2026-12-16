# Embed-finisher state (resume from here)

Updated: 2026-12-15 ~23:30 EST. Branch `feat/ceti-code-console` head `828d217`.
Do not touch assisted-mode worker files (uncommitted: RESULTS.md, run_tool_usage.py).

## Done
- Orientation: off condition 2/10 (suite rows t01,t02,t04,t05,t03,t06,t07,t12,t11,t08; remaining t09,t10). Screenshot 23-backup-proposal.png exists; assist-surfacing shot not yet captured.
- A/B runner ALREADY RUNNING detached (pid 1912, `run_assist_ab.py --resume assist-ab-qwen3b-base-1797245782.json --skip-test20`, port 11465, log `results/assist-ab-base-suite.log`). It gate-waits on LoRA ports; do NOT launch a duplicate. It will finish off t09/t10 then run ON.
- Calibration script written: `benchmarks/tool-usage/calibrate_predictive.py` (LOO + leave-one-task-out, engine constants K=12/MIN_SIM=0.20/MIN_EVID=3/MIN_NB=6). Outcomes: terminal tasks from 4 off stores + Gemma suite. No `outcome` embeddings exist in stores (OFF condition doesn't record them) — calibration builds from raw task outcomes. Script launched; writes `results/predictive-calibration.json` + `.md`.

## Running / next
1. Calibration script (background exec) → read aggregates from predictive-calibration.json.
2. A/B runner (pid 1912) → when off=12/12 and ON completes, aggregate from the JSON (suite_summary rates per condition).
3. Capture assist-surfacing screenshot if a window allows (scripted provider OK, label it).
4. Predictive A/B vs reactive: only if a window opens after LoRA rescore + assisted-mode measurement; else stage fixture + report pending.
5. PROGRESS entry (next § after assisted-mode §11) + verdict + recommended defaults; commit results + entry; run full suite; report.

## Box rules
LoRA has priority (ports 11462-64). Gate: obtainable RAM (MemAvailable+Balloon) ≥ ~2.6 GB. Embedding server :11435 shared infra — use, never restart/kill. Detached runs only; check with tail -5; keep outputs aggregate-only.
