## Assist A/B — qwen3b-base (2026-12-14T10:56:22Z)

Model: `Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf`. Seed-bank max overlap Jaccard 0.167.

### Tool-usage suite (runtime, shared store)

| task | OFF | ON | OFF calls | ON calls | OFF tok in | ON tok in |
|---|---|---|---|---|---|---|
| t01 | fail | INVALID | 8 | None | 12088 | None |
| t02 | fail | fail | 2 | 3 | 8225 | 8523 |
| t04 | fail | INVALID | 3 | None | 17151 | None |
| t05 | fail | fail | 1 | 0 | 3508 | 198 |
| t03 | fail | fail | 8 | 0 | 13132 | 286 |
| t06 | PASS | fail | 10 | 0 | 24096 | 165 |
| t07 | fail | fail | 9 | 1 | 7413 | 1790 |
| t12 | fail | fail | 10 | 0 | 19726 | 316 |
| t11 | PASS | fail | 6 | 1 | 14946 | 1890 |
| t08 | fail | fail | 1 | 0 | 3852 | 314 |
| t09 | fail | fail | 0 | 0 | None | 370 |
| t10 | fail | fail | 0 | 0 | None | 212 |

| metric | OFF | ON |
|---|---|---|
| pass | 2/12 | 0/10 |
| failed-call rate | 0.466 | 0.2 |
| off-path rate | 0.586 | 0.0 |
| malformed rate | 0.024 | 0.0 |
| loop tasks | 0 | 0 |
| tokens in | 124137 | 14064 |
| wall s | 115147.6 | 65799.8 |
| gated-out calls attempted | 0 | 0 |

