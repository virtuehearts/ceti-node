# Embedding-assist A/B verdict — base Qwen2.5-Coder-3B (2026-12-18)

Runner: `run_assist_ab.py --skip-test20 --resume assist-ab-qwen3b-base-1797245782.json`
(port 11465, llama-safe). OFF completed 2026-12-16; ON completed 2026-12-18
after 11 reboots, 20+ model-server restarts, and finisher-watcher pauses
(sys_measure priority). Transport-invalid attempts were rerun, never counted
as model failures; t01/t04 exhausted invalid attempts and are recorded
unpaired (excluded from paired stats). Seed-bank max overlap Jaccard 0.167.

## Results (valid rows)

| task | OFF | ON | OFF calls | ON calls | OFF tok-in | ON tok-in |
|---|---|---|---|---|---|---|
| t01 list-files | fail | INVALID | 8 | — | 12088 | — |
| t02 read-value | fail | fail | 2 | 3 | 8225 | 8523 |
| t03 search-string | fail | fail | 8 | 0 | 13132 | 286 |
| t04 write-file | fail | INVALID | 3 | — | 17151 | — |
| t05 edit-line | fail | fail | 1 | 0 | 3508 | 198 |
| t06 run-python | PASS | fail | 10 | 0 | 24096 | 165 |
| t07 shell-command | fail | fail | 9 | 1 | 7413 | 1790 |
| t08 fix-one-defect | fail | fail | 1 | 0 | 3852 | 314 |
| t09 find-and-fix | fail | fail | 0 | 0 | — | 370 |
| t10 script-from-spec | fail | fail | 0 | 0 | — | 212 |
| t11 git-status | PASS | fail | 6 | 1 | 14946 | 1890 |
| t12 distractor | fail | fail | 10 | 0 | 19726 | 316 |

| metric | OFF | ON |
|---|---|---|
| pass (paired valid) | 2/10 | 0/10 |
| pass (all rows) | 2/12 | 0/12 (2 invalid) |
| failed-call rate | 0.466 | 0.20 |
| off-path rate | 0.586 | 0.0 |
| malformed rate | 0.024 | 0.0 |
| loop tasks | 0 | 0 |
| gated-out calls attempted | 0 | 0 |
| tokens in | 124,137 | 14,064 |
| wall s (recorded) | 115,149 | 65,800 |

## Reading

Assist was demonstrably active on every valid ON row: 3 guidance examples
retrieved per task, tool presentation gated to 10–12 of 31 tools, and the
presented sets contained the tasks' key tools (verified in the ON store:
`git_status` presented for t11, `run_python`/`run_tests` for t06;
`gated_out_calls` = 0 — the model never reached for a hidden tool).

The failure mode is inaction, not misdirection. Under ON the base 3B
mostly stopped after one inference call with zero tool calls and claimed
completion (t03/t05/t06/t08/t09/t10/t12: `tools=[]`), losing both tasks
OFF passed (t06, t11). The error-rate and token improvements are
denominator artifacts of that inaction: ON made ~5 tool calls in total
against OFF's ~58. Cheaper and cleaner, but it did less and finished
nothing.

## Verdict

- `embedding_assist`: **keep default OFF.** Measured effect at base-3B
  scale is negative on verified completions (paired 0/10 vs 2/10, both
  OFF passes lost, no gains). Revisit only with a stronger WORKER
  (patched LoRA / 7B-class on the 3060) or a presentation retune
  (examples after first action rather than up front; wider always-include
  core), and re-measure before any flip.
- `predictive_routing`: **keep default OFF.** Calibration
  (`predictive-calibration.md`) shows a strong route-away signal
  (leave-one-task-out: confident p<0.4 → 10/10 actual failures, Brier
  0.089) but weak mid-range probability calibration and single-model
  volume (61 outcomes). No predictive-vs-reactive A/B has run yet (box
  window never opened after the assisted-mode measurement; fixture
  staged in EMBED-FINISHER-STATE.md). Flip only on A/B evidence.

## Infra honesty

ON ran under heavy box contention (prompt processing ~5 tok/s, model
load 320 s vs the suite runner's 300 s ready deadline — fixed in
fb55fd1 by retrying restarts through the window gate; conditions,
budgets, and scoring unchanged). Two ON tasks (t01, t04) never produced
a valid row despite 13/10 transport attempts. Wall times include
gate waits and restarts and are not comparable as latency. The paired
valid-row comparison is the defensible read; it favors OFF.
