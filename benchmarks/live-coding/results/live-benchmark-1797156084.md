# Live coding benchmark — standard preset

Same broken-Python-app task, same budget, same independent verifier (hash-pinned visible tests + held-out tests) for every provider. Success means the independent tests pass and the mission verifies — not that a report file exists.

| Provider | Model | Quant | Context | Tokens in | Tokens out | Calls | Tool calls | Elapsed s | Cost USD | Defects fixed | Held-out | Receipts | Verified |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| local | Qwen3.5-0.8B-Q4_K_M.gguf | Q4_K_M | 8192 | 47042 | 1553 | 10 | 16 | 629.4 | 0.0000 | 0/6 | 13/26 | 18/18 | False |

Per-defect detail and full evidence are in the JSON report. No cross-harness superiority claim is made: comparable benchmarks against other harnesses have not run.
