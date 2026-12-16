# Live coding benchmark — quick preset

Same broken-Python-app task, same budget, same independent verifier (hash-pinned visible tests + held-out tests) for every provider. Success means the independent tests pass and the mission verifies — not that a report file exists.

| Provider | Model | Quant | Context | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects fixed | Held-out | Receipts | Verified |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| openrouter | qwen/qwen3-coder-next | provider-hosted | 131072 | 62786 | 1298 | 9 | 9 | 24.8 | 0.0086 | 1/6 | 15/26 | 11/11 | False |
| amd | DeepSeek-V4.1-Flash | provider-hosted | 1048576 | 60995 | 3342 | 7 | 14 | 134.9 | unpriced | 4/6 | 22/26 | 16/16 | False |
| nvidia | nvidia/nemotron-3.5-lightning-30b-a3b | provider-hosted | 262144 | 29613 | 2359 | 4 | 7 | 22.4 | unpriced | 0/6 | 13/26 | 9/9 | False |

Per-defect detail and full evidence are in the JSON report. No cross-harness superiority claim is made: comparable benchmarks against other harnesses have not run.
