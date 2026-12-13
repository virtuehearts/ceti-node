# Live coding benchmark — Phase A.1 results

Task: deliberately broken Python shop application, six independent
defects, objective given to the agent only: "Inspect the
application, diagnose the failures, implement corrections, run the
tests and produce a verified report." Success = hash-pinned visible
tests + held-out tests (outside the agent workspace) pass and the
mission verifies. Broken baseline: held-out 13/26.

All runs below used the same task, criteria, and independent
verifier. Local runs: CPU-only sandbox (1.5 shared cores, 6 GB
cgroup), llama.cpp server, context 8192. Budgets (local modes):
40 calls / 400k input tokens / 80k output / 7200 s / 200 tool
executions / 3 retries. Cloud runs use the budget presets noted.

## Local WORKER — Qwen3.5-0.8B-Q4_K_M (579 MB)

Eight runs. Runs 1–7 each exposed a real harness defect (test
discovery, retry semantics, context budgeting, binary aliasing,
cumulative loop detection, in-workspace absolute paths, loop-hash
volatility, planner setup-task duplication); each was fixed and
regression-tested. Final run 8 (`worker-1797128400.json`):

- 0/6 defects, held-out 13/26, job paused (second loop trip)
- 10 inference calls, 10 tool calls, 982 s
- 46,277 tokens in / 2,057 out, cost $0
- receipts 12/12 verified, tests hash-unchanged
- peak RSS: harness 31 MB, llama-server 1,309 MB
- Behaviour: ran the tests, fixated on editing test files with
  wrong paths, never read the application source. Honest 0.8B
  capability limit; harness loop correction + pause behaved
  correctly.

## Local REASONER — Qwen2.5-Coder-3B-Instruct-Q4_K_M (2.10 GB)

The 7B Q4_K_M cannot run on this sandbox (weights + KV exceed the
6 GB cgroup; mmap thrash measured at 56% iowait). The RTX 3060
runbook uses the 7B on GPU. Final run
(`reasoner-1797136792.json`, resumed after two sandbox restarts):

- 0/6 defects, held-out 13/26, job budget_exhausted (seconds)
- 23 inference calls, 23 tool calls, 2,596 s post-resume segment
- 90,183 tokens in / 3,117 out, cost $0
- receipts 25/25 verified, tests hash-unchanged
- Behaviour: looped on an edit whose old_text never matched;
  loop detection (after the embedded-timing fix) fired the
  correction and the model changed approach, but never landed a
  successful edit. Recovery across restarts preserved calls,
  budgets, journal, and receipts.

## Local SWITCH — worker 0.8B → reasoner 3B (`switch-1797145214.json`)

- 0/6 defects, held-out 13/26, job budget_exhausted (calls)
- 40 inference calls, 30 tool calls
- 190,412 tokens in / 3,872 out, cost $0
- receipts 32/32 verified, tests hash-unchanged
- **Routing evidence:** five `model_switch` events. The worker
  looped on file reads; per-call loop detection fired the
  correction and escalated to the reasoner mid-task
  (`worker -> reasoner`, escalation_reason `failures=2`), with
  task state, messages, and budgets carried across the switch;
  later tasks returned to the worker local-first and escalated
  again. Switching between these two local models did **not**
  improve verified completion on this task (0/6 in all three
  local modes).

## Cloud validation (`scripts/benchmark_live.py`)

Same task/budget/verifier per provider; keys env-only. Six
validation rounds; each exposed harness defects that were fixed
(privacy-gate disclosure value, provider 404 fail-fast,
verify_task success classification, finish guidance, truncated
tool-arg JSON, verification-failure feedback, planner criteria
sanitization, consecutive bare-JSON parsing).

Final round (standard preset, `live-benchmark-1797151113.md`):

| Provider | Model | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects | Held-out | Receipts | Mission verified |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| openrouter | qwen/qwen3-coder-next | 211,797 | 3,573 | 19 | 18 | 324.3 | 0.0283 | 3/6 | 21/26 | 20/20 | yes (job) |
| amd | DeepSeek-V4.1-Flash | 154,688 | 4,272 | 15 | 21 | 469.1 | unpriced | 3/6 | 21/26 | 23/23 | yes (job) |
| nvidia | nvidia/nemotron-3.5-lightning-30b-a3b | 202,281 | 7,524 | 19 | 18 | 221.1 | unpriced | 3/6 | 21/26 | 20/20 | no |

"Mission verified" = the job reached `verified_complete` against
the mission criteria (visible tests + report + receipts). The
benchmark's stricter verdict also requires the held-out tests to
pass; all three providers fixed the visible-test defects and
missed held-out edge cases (3/6), so benchmark `verified=False`
for every run. Earlier rounds: best defect counts were 4/6
(OpenRouter standard, validation 5; AMD quick, validation 3).

Input-token economics: each cloud call resends ~12–15k input
tokens (system + tool schemas + history + retrieval); the
standard preset's 400k input cap binds at ~27–34 calls.

## Crash recovery (`crash_recovery_test.py`)

Worker subprocess SIGKILLed mid-mission (journal 4 rows, calls 3),
restarted on the same store. Before/after restart numbers are
identical: calls 3, usage 13,556 tokens, journal 4 rows, tasks 5;
status reconciled `running → interrupted` after lease expiry;
completed operations not repeated (idempotency keys); receipts
23/23 verified after resume; no orphan workers. The resumed
mission ran to 12 calls and paused on the loop guard.
(`crash-recovery-1797151717.json`; rerun with the corrected
resume check in flight at writing.)

Supplementary evidence: three sandbox restarts during Phase A.1
killed live benchmark missions; SQLite job state survived intact
each time and missions resumed via recover + resume.

## Honesty notes

- No run — local or cloud — passed the held-out suite. The
  strongest result is 4/6 defects (cloud). Local 0.8B/3B models
  on this CPU sandbox cannot complete the task; the RTX 3060
  workstation run (7B on GPU) is the meaningful local test and
  has not run yet.
- Receipts verified 100% in every recorded run; visible and
  held-out test files were hash-unchanged in every run.
- No superiority claim over OpenClaw/Hermes is made: comparable
  benchmarks have not run (Phase D).
- The Kaggle T4 GPU test is a standalone experiment, not part of
  Phase A.1 evidence (Jero, 2026-12-12 21:08).
