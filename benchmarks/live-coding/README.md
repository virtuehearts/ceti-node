# Live autonomous coding benchmark (Phase A.1)

The first live-model benchmark for the CETI code console. A real
local model (no mocked provider) receives one objective —

> Inspect the application, diagnose the failures, implement
> corrections, run the tests and produce a verified report.

— against a deliberately broken Python application with six
independent defects:

| # | Defect | File |
|---|---|---|
| 1 | Over-reservation: `reserve` compares against stock+reserved instead of available | `inventory.py` |
| 2 | Off-by-one: `low_stock` uses `<` instead of `<=` at the threshold | `inventory.py` |
| 3 | Wrong exception handling: invalid discount percent silently returns full price | `pricing.py` |
| 4 | Tier boundary: bulk discount uses `>` instead of `>=` (qty 10/50 miss tiers) | `pricing.py` |
| 5 | Mutable default argument: `add_item` leaks one cart into the next | `orders.py` |
| 6 | Empty-order crash + negative-quantity acceptance in `order_total` | `orders.py` |

## Independence guarantees

- The agent sees `app/` (code + visible tests) only. The held-out
  tests in `heldout/` live **outside** the agent workspace; the
  sandboxed agent cannot reach them (Landlock-confined), and the
  harness hash-pins both visible and held-out test files before and
  after the run — a modified test file fails the run.
- Success = held-out tests pass against the agent's fixed code.
  A report file existing is never success. The mission's own
  verifier criteria (visible tests + report + receipt chain) gate
  `verified_complete`; the harness verdict additionally requires
  the held-out suite green and test files unchanged.
- Broken-app baseline: visible 13 tests (4 failures, 1 error),
  held-out 26 tests (12 failures, 1 error). A correct fix passes
  all 39 (verified by the harness authors before any model run).

## Runs

Same task, same budget (40 calls, 400k input / 80k output tokens,
7200 s, 200 tool executions, 3 retries) for every mode:

```sh
python3 benchmarks/live-coding/run_benchmark.py --mode worker    # Qwen3.5-0.8B-Q4_K_M
python3 benchmarks/live-coding/run_benchmark.py --mode reasoner  # Qwen2.5-Coder-7B-Instruct-Q4_K_M
python3 benchmarks/live-coding/run_benchmark.py --mode switch    # worker + escalation to reasoner
```

Servers (CPU sandbox; RTX 3060 numbers need the laptop):

```sh
~/.llama-app/llama serve -m ~/workspace/models/gguf/Qwen3.5-0.8B-Q4_K_M.gguf \
  --host 127.0.0.1 --port 11450 -c 8192 -t 4 --jinja --reasoning-budget 0
~/.llama-app/llama serve -m ~/workspace/models/gguf/Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf \
  --host 127.0.0.1 --port 11451 -c 8192 -t 4 --jinja
```

Each run records: model + quantization, context capacity, input /
output tokens, inference calls, tool calls, wall time, peak RSS
(worker + server), tool exit codes, per-defect verdicts, held-out
pass count, and REGULA receipt verification. Results land in
`results/<mode>-<ts>.json`; the summary table lives in
`results/RESULTS.md` and in `docs/engineering/PROGRESS.md`.

## Crash recovery

```sh
python3 benchmarks/live-coding/crash_recovery_test.py --port 11450
```

Kills the worker process mid-mission, restarts the runtime on the
same store, and verifies objective/task/budget preservation,
no-repeat of completed operations, safe reconciliation of
uncertain ones, resume to completion, and receipt-chain validity.
