# Live coding benchmark — standard preset

Same broken-Python-app task, same budget, same independent verifier (hash-pinned visible tests + held-out tests) for every provider. Success means the independent tests pass and the mission verifies — not that a report file exists.

| Provider | Model | Quant | Context | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects fixed | Held-out | Receipts | Verified |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| openrouter | qwen/qwen3-coder-next | provider-hosted | 131072 | 211797 | 3573 | 19 | 18 | 324.3 | 0.0283 | 3/6 | 21/26 | 20/20 | False |
| amd | DeepSeek-V4.1-Flash | provider-hosted | 1048576 | 154688 | 4272 | 15 | 21 | 469.1 | unpriced | 3/6 | 21/26 | 23/23 | False |
| nvidia | nvidia/nemotron-3.5-lightning-30b-a3b | provider-hosted | 262144 | 202281 | 7524 | 19 | 18 | 221.1 | unpriced | 3/6 | 21/26 | 20/20 | False |

Per-defect detail and full evidence are in the JSON report. No cross-harness superiority claim is made: comparable benchmarks against other harnesses have not run.
