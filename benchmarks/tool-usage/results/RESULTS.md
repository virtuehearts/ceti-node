## gemma-3-4b-it — merged valid window (2026-12-13/14)

- Model: `gemma-3-4b-it-Q4_K_M.gguf` (Q4_K_M, sha256 `04a43a22e8d2…`), ctx 8192, LoRA: none
- Template: `gemma3-tool-template.jinja` via `--server-args` (stock template breaks llama.cpp tool parsing)
- Binaries: t01/t02 on llama-app build 11941; later attempts on `llama-safe` via `LLAMA_BIN` (llama-app SIGILLs on the post-replacement VM incarnation)
- Tool-call probe: structured=1 content_parsed=0 parse_failures=0
- Passed **0/2** valid tasks; first-tool correct 0%; key tools 0%; parse failures 0 (0.00/call); failed tool calls 5/7 (71%); loops in 0 task(s); cliff: t01 (list-files, level 1)
- Merged data: `gemma-3-4b-it-full.json` (from `gemma-3-4b-it-1797183805.json`, `gemma-3-4b-it-1797201662.json`)

| Task | Lvl | Pass | Tools | Failed | Parse fail | Loops | Calls | Tok in/out | Wall s | Status |
|---|---|---|---|---|---|---|---|---|---|---|
| t01 list-files | 1 | FAIL | 7 | 5 | 0 | 0 | 2 | 7532/718 | 1247 | waiting_approval |
| t02 read-value | 1 | FAIL | 0 | 0 | 0 | 0 | 7 | 9713/426 | 1688 | budget_exhausted |

Failure modes (both judgment/initiative, never format):
t01 fixated on provisioning (seven `install_capability`
calls, then an approval-gated host install; parked at
`waiting_approval`). t02 never called a tool: empty turn
→ claim → verification failed → narration ("I need to
create the `answer.txt` file…") with no tool call → claim
→ verification failed → budget exhausted; receipts 1/1
verified, `answer.txt=''` vs want `'8471'`.

Not completed validly in the window: t04, t05, t03, t06,
t07, t12, t11, t08, t09, t10. A t04/t05 attempt on
2026-12-14 02:46Z was transport-invalidated (three
`provider_error: URLError` per job after the LoRA
track's server resumed on :11462 and contended the box;
t05 settled in 5 s with no usage recorded) and is
excluded from findings; its JSON is preserved as
`invalid-transport-1797216350.json`. The window then
closed under the yield rule (LoRA ports up = gate
closed). Box gate used obtainable memory
(MemAvailable + virtio Balloon ≥ 3800 MB) because the
balloon makes a literal MemAvailable > 3.5 GB
unreachable on this VM (verified by controlled
allocation probe, 2026-12-13).
