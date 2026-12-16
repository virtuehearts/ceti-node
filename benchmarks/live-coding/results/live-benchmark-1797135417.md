# Live coding benchmark — standard preset

Same broken-Python-app task, same budget, same independent verifier (hash-pinned visible tests + held-out tests) for every provider. Success means the independent tests pass and the mission verifies — not that a report file exists.

| Provider | Model | Quant | Context | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects fixed | Held-out | Receipts | Verified |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| openrouter | qwen/qwen3-coder-next | provider-hosted | 131072 | 245079 | 3920 | 22 | 19 | 219.4 | 0.0325 | 4/6 | 22/26 | 21/21 | False |
| amd | DeepSeek-V4.1-Flash | provider-hosted | 1048576 | 404727 | 17858 | 26 | 31 | 835.1 | unpriced | 3/6 | 21/26 | 33/33 | False |
| nvidia | nvidia/nemotron-3.5-lightning-30b-a3b | provider-hosted | 262144 | 38965 | 4227 | 5 | 6 | 33.1 | unpriced | 0/6 | 13/26 | 8/8 | False |

Per-defect detail and full evidence are in the JSON report. No cross-harness superiority claim is made: comparable benchmarks against other harnesses have not run.
