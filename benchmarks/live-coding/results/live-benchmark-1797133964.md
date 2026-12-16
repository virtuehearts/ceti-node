# Live coding benchmark — standard preset

Same broken-Python-app task, same budget, same independent verifier (hash-pinned visible tests + held-out tests) for every provider. Success means the independent tests pass and the mission verifies — not that a report file exists.

| Provider | Model | Quant | Context | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects fixed | Held-out | Receipts | Verified |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| openrouter | qwen/qwen3-coder-next | provider-hosted | 131072 | 412402 | 3847 | 34 | 33 | 153.2 | 0.0526 | 3/6 | 21/26 | 35/35 | False |
| amd | DeepSeek-V4.1-Flash | provider-hosted | 1048576 | 417624 | 12010 | 27 | 30 | 720.1 | unpriced | 3/6 | 21/26 | 32/32 | False |
| nvidia | nvidia/nemotron-3.5-lightning-30b-a3b | provider-hosted | 262144 | 30047 | 2522 | 4 | 5 | 53.3 | unpriced | 0/6 | 13/26 | 7/7 | False |

Per-defect detail and full evidence are in the JSON report. No cross-harness superiority claim is made: comparable benchmarks against other harnesses have not run.
