# Live coding benchmark — quick preset

Same broken-Python-app task, same budget, same independent verifier (hash-pinned visible tests + held-out tests) for every provider. Success means the independent tests pass and the mission verifies — not that a report file exists.

| Provider | Model | Quant | Context | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects fixed | Held-out | Receipts | Verified |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| openrouter | qwen/qwen-2.5-coder-32b-instruct | provider-hosted | 131072 | None | None | 1 | 0 | 7.4 | unpriced | 0/6 | 13/26 | 2/2 | False |
| amd | DeepSeek-V4.1-Flash | provider-hosted | 1048576 | None | None | 1 | 0 | 8.3 | unpriced | 0/6 | 13/26 | 2/2 | False |
| nvidia | nvidia/nemotron-3.5-lightning-30b-a3b | provider-hosted | 262144 | None | None | 1 | 0 | 6.5 | unpriced | 0/6 | 13/26 | 2/2 | False |

Per-defect detail and full evidence are in the JSON report. No cross-harness superiority claim is made: comparable benchmarks against other harnesses have not run.
