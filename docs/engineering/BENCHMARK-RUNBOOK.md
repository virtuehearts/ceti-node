# Live coding benchmark runbook

`scripts/benchmark_live.py` runs CETI's live autonomous coding
benchmark across inference providers with everything else held
constant: the same deliberately broken Python application
(`benchmarks/live-coding/app/`), the same objective given to
the agent ("Inspect the application, diagnose the failures,
implement corrections, run the tests and produce a verified
report."), the same budget preset, and the same independent
verifier.

Verification is independent of the agent: visible tests are
hash-pinned before and after the run, and 26 held-out tests
live outside the agent's workspace. A run counts as verified
only when the held-out tests pass, the test files are
unchanged, and the mission itself reaches
`verified_complete`. A report file existing proves nothing.

## Providers

| Provider | Endpoint | Key env var | Default model |
|---|---|---|---|
| `local` | `CETI_LOCAL_BASE` (default `http://127.0.0.1:11450/v1`) | — | from `/props` or `--local-model` |
| `openrouter` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | `qwen/qwen-2.5-coder-32b-instruct` |
| `amd` | `https://api.tokenlab.amd.com/v1` | `AMD_API_KEY` or `TOKENLAB_API_KEY` | `DeepSeek-V4.1-Flash` |
| `nvidia` | `https://integrate.api.nvidia.com/v1` | `NVIDIA_API_KEY` | `nvidia/nemotron-3.5-lightning-30b-a3b` (verified in the NVIDIA model list; no Qwen coder model is listed there) |

Keys are read from the environment at runtime only. A missing
key skips that provider with a clear message; the run
continues. Keys are never written to disk, logs, or results.

Cloud providers require `--allow-cloud-data`. The benchmark
workspace is synthetic code written for this benchmark (a
small inventory/pricing/orders app with planted defects); the
flag records the operator's explicit decision to send that
workspace content to the selected provider. Without the flag,
cloud providers are skipped.

## Running

Local GPU model only (after starting llama-server, see
`RTX3060-RUNBOOK.md`):

```powershell
python scripts/benchmark_live.py --providers local --preset standard
```

Local + OpenRouter + AMD comparison (PowerShell):

```powershell
$env:OPENROUTER_API_KEY = "<your key>"
$env:AMD_API_KEY = "<your key>"
python scripts/benchmark_live.py --providers local,openrouter,amd --preset quick --allow-cloud-data
```

Budget presets (`--preset`): `quick` (15 calls, 60k input
tokens, 900 s), `standard` (60 calls, 400k input tokens,
7200 s), `deep` (250 calls, 2M input tokens, 28800 s). Use
the same preset for every provider in a comparison — the
script applies one preset to all providers in an invocation.

Model overrides: `--local-model`, `--openrouter-model`,
`--amd-model`, `--nvidia-model`. Local context capacity is
read from llama-server `/props` (or `--local-context`).

## Output

Results land in `benchmarks/live-coding/results/`:

- `live-benchmark-<ts>.json` — full evidence per provider:
  model, quantization, context, tokens in/out, inference
  calls, tool calls, elapsed, cost, exit codes, per-defect
  verdicts, held-out pass count, receipt verification,
  peak RSS, model switches.
- `live-benchmark-<ts>.md` — the summary table.

Cost: local runs are $0. OpenRouter cost is computed from
the provider's published per-token pricing (fetched from the
public model list at run time) applied to reported usage.
AMD TokenLab and NVIDIA free-tier runs are unpriced (no
published per-token price in the API response) and reported
as "unpriced" rather than estimated.

## The local two-model modes

`benchmarks/live-coding/run_benchmark.py` additionally
supports the local WORKER/REASONER comparison used in the
Phase A.1 report:

```bash
python3 benchmarks/live-coding/run_benchmark.py --mode worker    # small local model
python3 benchmarks/live-coding/run_benchmark.py --mode reasoner  # stronger local model
python3 benchmarks/live-coding/run_benchmark.py --mode switch    # worker + escalation to reasoner
```

The `switch` mode is the adaptive-routing evidence: the
worker starts the mission and the router escalates to the
reasoner mid-mission (tool-parse failures, loops, compile
failures, missing capability, context overflow) with task
state, budgets, and context preserved; switches are recorded
in the result JSON.

## Honesty notes

- CPU-only local runs are slow; token rates and elapsed
  times are reported as measured.
- No superiority claim over OpenClaw, Hermes, or any other
  harness is made: comparable cross-harness benchmarks have
  not run.
- A provider that cannot tool-call reliably will show it in
  the results (parse failures, loops, unverified completion).
  That is evidence, not a script failure.
