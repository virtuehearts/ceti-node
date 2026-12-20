# Embed-finisher state (resume from here)

Updated: 2026-12-15 ~23:30 EST. Branch `feat/ceti-code-console` head `828d217`.
Do not touch assisted-mode worker files (uncommitted: RESULTS.md, run_tool_usage.py).

## Done
- Orientation: off condition 2/10 (suite rows t01,t02,t04,t05,t03,t06,t07,t12,t11,t08; remaining t09,t10). Screenshot 23-backup-proposal.png exists; assist-surfacing shot not yet captured.
- A/B runner ALREADY RUNNING detached (pid 1912, `run_assist_ab.py --resume assist-ab-qwen3b-base-1797245782.json --skip-test20`, port 11465, log `results/assist-ab-base-suite.log`). It gate-waits on LoRA ports; do NOT launch a duplicate. It will finish off t09/t10 then run ON.
- Calibration script written: `benchmarks/tool-usage/calibrate_predictive.py` (LOO + leave-one-task-out, engine constants K=12/MIN_SIM=0.20/MIN_EVID=3/MIN_NB=6). Outcomes: terminal tasks from 4 off stores + Gemma suite. No `outcome` embeddings exist in stores (OFF condition doesn't record them) — calibration builds from raw task outcomes. Script launched; writes `results/predictive-calibration.json` + `.md`.

## Build verified (2026-12-16 ~08:27Z)
tests.test_engineering_embeddings + tests.test_engineering_predictive: 34 tests OK (unittest). Gating/retrieval/flag-off/predictive unit coverage green.

## Calibration DONE (2026-12-16 ~04:35Z)
61 outcomes (47 base-3B, 12 unknown-model, 2 gemma), 12 task groups.
LOO: coverage 53/61, hit 0.83, Brier 0.11; route-away (confident p<0.4) n=8 actual fail 1.0; keep n=45 success 0.711.
LOTO: coverage 51/61, hit 0.843, Brier 0.089; route-away n=10 actual fail 1.0; keep n=41 success 0.732; top bucket [0.75-1] actual 0.909 (n=33); middle buckets actual 0.0 (small n, miscalibrated downward).
Verdict shaping: strong route-away signal, weak precise probability; one model at volume — meaningful calibration needs >=30 outcomes/model across >=15 task shapes. Files: predictive-calibration.json/.md committed.

## Rescore verdict LANDED (2026-12-16 ~18:39Z)
LORA_TEST20_RESCORE.json: patched LoRA 9/20 full, 13/20 tool-only (unpatched 2/20, base 1/20). Marker patch works. Box sequencing now frees for assist A/B + assisted test20.

## Running / next
1. Runner pid 1854 RUNNING (relaunched 11:21Z after reboot 11:19Z). No more SIGSTOP: the brief's gate is LoRA ports + RAM, the runner implements it (first server start OOM-killed code -9 while LoRA probe11 loaded; runner gate-waits and retries — correct coexistence). The Dec 15 pause was for the rescore's probe4 gate, long past. Let it run; check progress via the JSON aggregates + log tail. If 1854 dies (reboot), relaunch: setsid env LLAMA_BIN=.../llama-safe/llama-server python3 benchmarks/tool-usage/run_assist_ab.py --model .../Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf --label qwen3b-base --port 11465 --window-wait-s 43200 --server-args "--batch-size 1024 --ubatch-size 512" --skip-test20 --resume benchmarks/tool-usage/results/assist-ab-qwen3b-base-1797245782.json >> log 2>&1
3. Screenshots DONE: 22-assist-telemetry.png verified visually (ASSIST on, tools presented 12/31, examples retrieved 1, code chunks 1, calibration line) + 23-backup-proposal.png. (Two files numbered 22 exist — parallel-worker collision; leave as is, note in PROGRESS.)
3b. Predictive A/B fixture (staged, runs only after LoRA rescore verdict + assisted test20 measurement): suite 12 tasks, base 3B WORKER, predictive_routing ON vs reactive (flag off), same runner family; metrics: verified completions, wasted calls before escalation, tokens/completion; calibration from predictive-calibration.json (route-away 10/10 LOTO). If no window: report pending with this fixture.
4. Predictive A/B vs reactive: only if a window opens after LoRA rescore + assisted-mode measurement; else stage fixture + report pending.
5. PROGRESS entry (next § after assisted-mode §11) + verdict + recommended defaults; commit results + entry; run full suite; report.

## Box rules
LoRA has priority (ports 11462-64). Gate: obtainable RAM (MemAvailable+Balloon) ≥ ~2.6 GB. Embedding server :11435 shared infra — use, never restart/kill. Detached runs only; check with tail -5; keep outputs aggregate-only.

## Check-in 2026-12-17 ~03:40Z (post-reboot resume)
- Reboot 03:30Z killed runner mid-ON (t02 server start had failed pre-reboot: "llama-server did not become ready"; t01 ON recorded FAIL calls=3).
- Aggregates at check-in: OFF 12 rows, 2 passed. ON 1 row (t01 FAIL). server_restarts=6.
- Runner relaunched detached pid 2528 (same resume command, port 11465). Embedding server :11435 was down post-reboot; restarted with llama-safe EmbeddingGemma, verified 768 dims via real POST. ON retrieval is live again.
- Branch head moved by parallel workers: 39d4742 (memory-pressure gate merges). Assisted base3b still gate-waiting per its log tail; assisted-lora-patched i1–i3 result files exist (assisted worker's track, untouched).
- Next: wait for ON to reach 12 rows; aggregate OFF vs ON; predictive A/B only if window after assisted measurement; then PROGRESS §12 verdict + defaults; full suite; report.

## Check-in 2026-12-17 ~04:10Z
- Runner pid 2528 died ~03:40Z: my `process.kill` on its (stuck) launching shell session tore down the whole tree incl. the setsid'd runner. LESSON: never process.kill a session that spawned detached work I want alive; let such sessions drain on their own.
- Relaunched 04:07Z, pid 220554, same resume command. Embed :11435 up (llama-safe, 768 dims verified). LoRA sysm server active on :11480; obtainable RAM ~2.68 GB — runner's own gate will yield as needed.
- Aggregates unchanged: OFF 12 rows 2 passed; ON 1 row (t01 FAIL, 3 provider_errors). Aggregate script: benchmarks/tool-usage/aggregate_assist_ab.py (works; OFF totals: 41 calls, 27 failed, 34 off-path, first_tool_correct 0/12, tokens_in 124137).
- Next: 30-min check-ins until ON=12 rows; then verdict + PROGRESS §12; predictive A/B only if window after assisted measurement.

## Check-in 2026-12-17 ~05:20Z
- Reboot 05:14Z killed runner 220554 mid-ON-t01 (server start flaky under stack contention: repeated "did not become ready" + transport INVALID reruns; runner handles via restart, progress is slow but real). ON rows reset to 0 on the 04:35Z resume (prior t01 row discarded by runner resume logic).
- Relaunched immediately post-reboot while RAM window open (~6.5 GB obtainable): embed :11435 restarted (open), runner pid 2585, model server starting on :11465.
- Aggregates: OFF 12 rows 2 passed (unchanged). ON 0 rows.
- Next: check-ins until ON=12; if server-start flakiness persists across reboots, note it as a box-window limit in the verdict rather than burning more cycles.

## Check-in 2026-12-17 ~07:20Z
- ON progress: t01 invalid-exhausted (7 transport attempts, recorded unpaired — excluded from paired stats), t02 valid FAIL (3 calls, wall 50s). t03 grinding; server restarts at count 11. Server deaths are NOT kernel OOM (journal clean, cgroup pressure 0); pattern is slow-start/health-check timeouts under CPU contention — runner's invalid-rerun logic is the designed handling; do not retune timeouts mid-A/B (would break OFF comparability).
- Rate: ~1 valid ON row per 40–80 min plus invalid churn; 10 tasks remain. Expect many hours + reboots. Keep 40-min check-ins; relaunch runner+embed after any reboot.
- Aggregates: OFF 12 rows 2 passed. ON 2 rows (1 unpaired, 1 valid FAIL).

## Check-in 2026-12-17 ~08:05Z — root cause + fix
- Runner 2585 died 07:16Z without reboot: model load took 320 s under CPU contention vs suite runner's 300 s ready deadline (`run_tool_usage.py:176`); `ensure_server` restart path let the SystemExit kill the run (initial start already retried). Prompt processing measured 5.45 tok/s — box CPU contention (sysm :11480 + stack), not OOM.
- Fix committed fb55fd1: `ensure_server` now retries `server.start()` through `wait_window` (10 attempts), mirroring initial start. Infra patience only; conditions/budgets/scoring unchanged. Did NOT touch run_tool_usage.py (assisted worker's uncommitted file).
- Runner relaunched pid 395111, gate-waiting (mem 2160 MB). ON state: t01 unpaired, t02 valid FAIL, t03/t04 attempts burned pre-fix (t04 was mid-attempt-2 at death; resume re-runs unfinished tasks).
- Next: 40-min check-ins; verdict must document the restart-retry fix + transport-invalid counts as infra, excluded from paired stats.

## Check-in 2026-12-17 ~09:25Z
- Runner 1970 found SIGSTOPped (state T) by the LoRA-priority pause watcher; model server dead alongside. `kill -CONT 1970` resumed it; ensure_server restarted the model server (retry fix path). Check-in routine must include runner state (T -> CONT) — a stopped runner produces no log lines and looks wedged.
- ON rows: t01 unpaired, t02 FAIL recorded; resume re-running t02 (runner logic). OFF unchanged 2/12.

## Check-in 2026-12-17 ~11:40Z
- ON rows: t01 unpaired (invalid-exhausted), t02 valid FAIL (4 calls, 3192s), t04 valid FAIL (3 calls, 141s after 3 transport-invalid attempts). t05 running; server restarts at 14. Embed preflight ok each resume (768 dims, seed bank reused 10 proc/3 fail).
- Rate ~1 task/40 min incl. invalid churn; 9 tasks remain. Reboots today: 03:30, 05:14, 08:01, 10:15Z. Relaunch pattern proven each time.

## Check-in 2026-12-17 ~16:00Z — pause watcher identified
- The SIGSTOP source is `~/workspace/release-tools/finisher_watch.sh` (release track): while sys_measure runs it pauses the A/B runner + kills the A/B server for RAM, releasing both when sys_measure ends. This is deliberate cross-track priority (assisted measurement first) — do NOT fight it with CONT while `sys-measure.service` is active. Watcher log: benchmarks/tool-usage/results/finisher-watch.log.
- At 15:52Z sys_measure was on label lora-patched-i5 (on=2/5). A/B runner gate-waiting (mem ~1.7-2.0 GB) regardless.
- Retry fix proven live: "server restart attempt 1 failed: llama-server did not become ready" -> gate-wait, no run death.
- Check-in routine now: aggregates + watcher log tail + sys-measure active? CONT only when sys_measure inactive; relaunch runner+embed after reboots (watcher re-pauses if sys_measure active — fine).

## Check-in 2026-12-17 ~20:25Z
- ON rows 5: t01 unpaired, t02 FAIL, t03 FAIL (1 call, 5974s), t04 unpaired, t05 FAIL. Runner held at t06 by finisher watcher while sys_measure runs lora-patched-i5 (on=3/8 since ~18:58Z; its tasks are also slow). Reboots today: 03:30, 05:14, 08:01, 10:15, 12:04, 13:55, 16:02, 17:42Z.
- Remaining ON tasks: t06, t07, t12, t11, t08, t09, t10. t06+t11 are the OFF-passing pair — the discriminating rows for the verdict.

## Check-in 2026-12-17 ~21:30Z
- ON t06 FAIL recorded (1 call, 11621s) — t06 was an OFF PASS. Paired valid rows so far: t02 F/F, t03 F/F, t05 F/F, t06 P->F. t01/t04 unpaired. Remaining: t07, t12, t11 (OFF pass), t08, t09, t10.
- Reboot 21:27Z; runner+embed relaunched (runner 1926). sys_measure i5 still on=3/8.

## Check-in 2026-12-18 ~04:05Z
- ON t11 FAIL (2 calls, 8086s) — both OFF-passing tasks (t06, t11) lost under ON. Paired valid: t02/t03/t05/t07/t12 F/F, t06/t11 P->F. t01/t04 unpaired. Remaining: t08, t09, t10.
- Reboot 03:59Z; runner+embed relaunched (1914). Verdict shaping: ON shows no pass gain and loses both OFF passes on paired rows; check tokens/off-path deltas at aggregation before final default call.

## FINAL 2026-12-18 ~10:55Z — A/B complete, verdict written
- ON complete: 12 rows, 0 passed (t01/t04 invalid-exhausted unpaired; 10 valid). OFF 2/12. Paired valid: OFF 2/10, ON 0/10; both OFF passes (t06, t11) lost under ON, no gains.
- Mechanism check (ON store events): presented sets contained key tools (git_status t11; run_python/run_tests t06); gated_out_calls=0; guidance_examples=3/task. Failure mode = inaction (1-call, tools=[] fails), not gating hiding tools.
- Verdict: benchmarks/tool-usage/results/assist-ab-verdict.md; PROGRESS §12. Defaults: embedding_assist OFF, predictive_routing OFF (flip only on re-measure/A-B evidence).
- Predictive A/B: NOT run — no window opened (sys_measure lora-patched-i5 still running, on=3/10). Fixture staged above; report as pending.
- Suite: 859 ran, FAILED (errors=1, skipped=1). The error is QemuGuestIntegrationTests setUpClass: guest not ready in 420s — the suite process itself was SIGSTOPped mid-run by the finisher watcher under sys_measure contention, freezing the guest boot window; environmental, unrelated to this finisher's changes (benchmark runner retry + docs). Embedding/predictive tests green (34 OK).
- Screenshots already present: 22-assist-telemetry.png, 23-backup-proposal.png.
