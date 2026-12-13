# Tool-usage test suite

Graduated single-purpose tasks that measure what a small local
model can actually do with CETI's tools. Built after the Phase
A.1 live benchmark, where Qwen2.5-Coder-3B scored 0/6 on a hard
multi-defect repair task: this suite finds the boundary between
"cannot use tools" and "cannot do hard tasks" with tasks a
competent tool user passes trivially.

## Entry point (stable)

```bash
python3 benchmarks/tool-usage/run_tool_usage.py \
    --model ~/workspace/models/gguf/Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf \
    --label qwen25-coder-3b
```

Options: `--lora <adapter.gguf>` (serve base + LoRA),
`--tasks t01,t02,t08` (subset), `--port` (default 11460),
`--ctx` (default 8192), `--out` (results dir),
`--server-args "..."` (extra llama-server args, recorded in
the results). The runner starts its own llama-server
(`--jinja`, reasoning budget 512, CPU), probes tool calling
once, runs the tasks through the real CETI runtime, stops
the server, and writes `results/<label>-<ts>.json`
(incrementally, per task) plus a summary section in
`results/RESULTS.md`.

**Gemma 3 note:** the stock Gemma 3 GGUF template cannot do
tool calls through llama.cpp (its `raise_exception`
alternation check breaks automatic tool-parser generation —
HTTP 400 on every tool-bearing request; Gemma's native
Python-style `tool_code` calls then fail the generated PEG
parser — HTTP 500). Use the suite's tool-capable template,
which keeps Gemma's turn tokens and uses the JSON
`<tool_call>` shape llama.cpp parses reliably:

```bash
python3 benchmarks/tool-usage/run_tool_usage.py \
    --model ~/workspace/models/gguf/gemma-3-4b-it-Q4_K_M.gguf \
    --label gemma-3-4b-it \
    --server-args "--chat-template-file benchmarks/tool-usage/gemma3-tool-template.jinja"
```

To evaluate a tool-calling LoRA against its base model, run the
suite twice with the same `--model`: once plain, once with
`--lora`. Same tasks, same budgets, same verifiers.

## Tasks

| ID | Name | Level | Exercises |
|---|---|---|---|
| t01 | list-files | 1 | list_files → write_file |
| t02 | read-value | 1 | read_file → write_file |
| t04 | write-file | 1 | write_file (exact content) |
| t05 | edit-line | 1 | read/edit one line |
| t03 | search-string | 1 | search_code → file:line |
| t06 | run-python | 1 | run_python (math in Python) |
| t07 | shell-command | 1 | run_console/run_command |
| t12 | distractor | 1 | read the right file, ignore the decoy |
| t11 | git-status | 2 | git_status |
| t08 | fix-one-defect | 2 | read → edit → run_tests (+ held-out) |
| t09 | find-and-fix | 2 | diagnose across files (+ held-out) |
| t10 | script-from-spec | 2 | write script → run → verify output |

Definitions live in `tasks.py`: objective, CETI criteria,
workspace setup, an independent deterministic verifier, held-out
tests (outside the workspace, hash-pinned before/after), and the
expected tool usage.

## Scoring

Pass/fail is decided by the independent verifier over the
finished workspace — never by model prose. Per task the runner
records: tool sequence, failed tool calls (`exit_status=error`),
malformed tool calls (`tool_parse_failed` events), loop
corrections, first-tool correctness, key-tool presence, tokens,
inference calls, wall time, and REGULA receipt verification.
The summary reports the pass rate by level, tool-reliability
rates, and the difficulty cliff (first failing task in ladder
order).

Budgets per task are deliberately small (12 calls, 150k input
tokens): simple tasks should finish in a few calls; a
model that loops burns its budget and fails — that is data, not
a harness defect. The wall budget (5400s) and the suite-local
transport timeout (1800s, vs the product 180s) are sized for
CPU-sandbox first-token latency (a multi-thousand-token worker
prompt can take minutes to process under memory contention);
the call/token budgets are the capability-relevant limits and
match across models. Simple-task success does not imply hard-task
competence; the suite's job is to name the boundary.
