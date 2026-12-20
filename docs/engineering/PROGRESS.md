# CETI code console — Phase A progress log

Branch: `feat/ceti-code-console`. Phase A is **not merged and not
released** until the gates below pass and the operator approves the
merge. This file is the milestone log template plus the current baseline.
Entries are added as work lands; nothing here is backdated or claimed
before it is verified.

CETI-node — from sovereign AI terminal to sovereign autonomous workstation.

## Baseline (before Phase A changes)

Recorded before Phase A work began on this branch:

- Test suite: **333 tests**.
- Pre-existing failure: **1** —
  `test_tts_bundle.test_no_model_cache_or_output_shipped`
  (pre-existing; not introduced by Phase A, and Phase A must not mask it).
- Skips: **1** (Windows-specific).
- Everything else passing at baseline.

Rule: every Phase A milestone entry records the test count and failures
at that point, compared against this baseline. A new failure is a
regression until proven otherwise; fixing the pre-existing failure is
welcome but must be recorded as its own change, not absorbed silently.

## Phase gates

### Gate A — runtime foundation

- [x] `hub/engineering/store.py`: SQLite schema (jobs, tasks, steps,
      events, approvals, evidence, receipts, usage, memory_notes) with
      transactional state transitions.
- [x] `hub/engineering/runtime.py` + `worker.py`: execution cycle with
      claim/retrieve/propose/gate/execute/checkpoint/verify/receipt.
- [x] `hub/engineering/policy.py`: deny-by-default classification,
      action-hash approvals (single-use, expiring), persisted budgets.
- [x] `hub/engineering/executor.py`: fixed-argv subprocess boundary,
      timeouts, output caps, scrubbed environment.
- [x] `hub/engineering/verifier.py`: independent acceptance checks;
      model claims never self-verify.
- [x] `hub/engineering/receipts.py`: REGULA_CORE signed receipts,
      hash-chained, tamper-detectable.
- [x] `hub/engineering/router.py`: local-first provider profiles with
      usage accounting (unknown recorded as unknown).
- [x] `hub/engineering/context.py`: indexing, targeted retrieval,
      structured compaction; context-efficiency metrics recorded.
- [x] `hub/engineering/tools/`: shell, filesystem, browser, adb, ssh,
      git, build — registered with schemas and side-effect classes.
- [x] `hub/autonomy.py`: CLI (start/status/resume/stop/approvals/
      receipts).
- [x] Recovery: kill/restart during safe work resumes without duplicate
      non-idempotent actions; budgets unchanged.
- [x] Tests: new autonomy tests pass; baseline suite shows no new
      failures (333 baseline, 1 pre-existing failure, 1 Windows skip).

### Gate B — console

- [x] `hub/console_bridge.py`: structured bridge; policy identical for
      CLI and UI.
- [x] `web_ui.html` CETI code console: header telemetry strip
      (measured-or-unknown values only), workspace tree, MYA ENGINEERING
      SESSION, TERMINAL / ARTIFACTS / TELEMETRY / APPROVALS tabs.
- [x] Approvals UI shows canonical action, hash, expiry.
- [x] Console verified in a real browser (fresh load), not only by
      unit tests.

### Gate C — documentation and benchmark scaffolding

- [x] `docs/AUTONOMY.md` — architecture, cycle, schema, states,
      providers, tools, approvals, receipts, recovery, limitations.
- [x] `docs/SECURITY.md` — threat model, controls, non-sandbox scope,
      physical-write policy.
- [x] `docs/AUTONOMY-BENCHMARK.md` — protocol, fixtures, metrics,
      targets (proposed, not measured), results template.
- [x] `docs/engineering/benchmark_harness.py` — local-only record
      validation + metric computation stub; runs no harness.
- [x] `docs/engineering/PROGRESS.md` — this log.
- [ ] Benchmark comparison runs (CETI vs. pinned OpenClaw/Hermes) —
      **not started**; no results exist yet.

### Gate D — first mission groundwork (Hipstreet Titan)

- [x] `engineering/tablet/README.md` — mission plan and safety gates.
- [x] `engineering/tablet/adb_audit.py` — read-only audit, dry-run by
      default, fixed argv, mocked-subprocess tests.
- [x] `engineering/tablet/sunxi_research.md` — research plan and
      source checklist (no board support asserted).
- [x] `engineering/tablet/build_plan.md` — isolated build environment
      plan; stops at checksummed artifact + instructions.
- [ ] Physical audit run against the actual tablet (device not in
      sandbox; requires operator + hardware).
- [ ] Board/SoC identification from audit evidence.
- [ ] Bootable image built and checksummed (after audit + research).
- [ ] Physical boot test on microSD with original Android preserved.
- [ ] Any device write — **out of Phase A scope**; requires the future
      supervised workflow and explicit operator authorization.

## Milestone log

Template — copy per entry:

```markdown
### <date> — <milestone title>
- Scope: <what changed, files/modules>
- Tests: <suite count, pass/fail/skip vs. baseline; new tests added>
- Evidence: <commands run, artifacts, hashes>
- Gates affected: <A/B/C/D checklist items closed or opened>
- Open issues: <known gaps, blockers>
```

### 2026-12-12 — Phase A documentation and tablet groundwork

- Scope: `docs/AUTONOMY.md`, `docs/SECURITY.md`,
  `docs/AUTONOMY-BENCHMARK.md`, `docs/engineering/PROGRESS.md`,
  `docs/engineering/benchmark_harness.py` (+ tests),
  `engineering/tablet/` (README, `adb_audit.py` + tests,
  `sunxi_research.md`, `build_plan.md`, `image_manifest.py` + tests),
  minimal links in `README.md` and `TEST-PLAN.md`. No runtime code
  (`hub/engineering/*`, `hub/autonomy.py`, `hub/console_bridge.py`,
  `hub/codeagent.py`, `hub/web.py`, `hub/web_ui.html`) touched by this
  work package.
- Tests: tablet tests and benchmark-harness tests run locally (see
  work-package report for counts). Baseline suite unchanged by this
  package (docs + isolated scripts only).
- Evidence: test output recorded in the work-package report; scripts are
  dry-run/read-only by default.
- Gates affected: Gate C documentation items; Gate D groundwork items.
- Open issues: physical tablet audit, board identification, image build,
  and boot test all still require the actual hardware. Benchmark
  comparisons not started; no superiority claim exists.

### 2026-12-12 — Phase A runtime, console, and integration verification

- Scope: `hub/autonomy.py`, `hub/engineering/` (store, planner,
  runtime, worker, router, context, policy, executor, verifier,
  receipts, tools), `hub/console_bridge.py`, `/api/engineering` routes
  in `hub/web.py`, CETI code console in `hub/web_ui.html`, additive
  adapters in `hub/codeagent.py`, `hub/cloud.py`, and `hub/servers.py`,
  root `AGENTS.md` / `SECURITY.md` / `SOUL.md`, and `.gitignore`.
  Integration fixes normalized operator acceptance criteria into
  structured verifier criteria, exposed latest-usage/lease/checkpoint
  store getters to the bridge, used the actually routed provider in
  telemetry when usage exists, and added a confined operator editor
  save/read path (`/api/engineering/jobs/<id>/file`) with checkpoint,
  event, and artifact recording.
- Tests: full repository suite **457 tests**, **1 failure**, **1 skip**.
  The failure is the pre-existing baseline failure
  `test_tts_bundle.test_no_model_cache_or_output_shipped`; the skip is
  the Windows-only TTS `.bat` test. No new failures vs. the 333-test
  baseline. Tablet groundwork: **35 tests OK**. Benchmark bookkeeping:
  **12 tests OK**. Relative Markdown link check: **61 links, 0
  missing**.
- Evidence: targeted integration suite (verifier, bridge, web, runtime,
  autonomy preview) **89 tests OK**. Mock-provider runtime smoke:
  string criteria normalized, job reached `verified_complete`, 1
  verified completion, 1 receipt, receipt verification rate 1.0,
  32.0 tokens per verified completion in the mock run. Approval smoke:
  `waiting_approval` -> approve -> resume -> `reported`, with the
  mocked `fetch_url` journal row `finished`. HTTP smoke against the
  real Handler with a temp data dir: `/` 200 with console + chat views,
  profiles `['local']` with no `key_env` leak, job creation returned
  structured criteria, editor save/read returned the saved content,
  events/telemetry/verify returned 200, cross-origin POST returned
  403, and the real worker honestly reached `interrupted` because no
  local llama server/GPU/API key exists in the sandbox. Browser smoke
  (Playwright/Chromium, desktop 1440x900 and mobile 390x780): console
  is the default view, all four panels visible, criteria + save
  controls visible, Chat remains reachable and persists as last tab,
  clearing the last-tab key returns to the console default, and mobile
  body width matched the 390px viewport.
- Gates affected: Gate A runtime foundation items and Gate B console
  items are closed for Phase A software verification. Gate C benchmark
  comparison runs remain not started. Gate D physical items remain
  open.
- Open issues: no live-model completion has been verified in this
  sandbox (no local llama server, GPU, or provider key); the tablet
  physical audit, board identification, image build, SD write, and
  boot test require Jero's hardware and explicit authorization. Merge
  remains Jero's decision; this branch is not published, merged, or
  deployed.

## Capability phase (2026-12-12, Jero's order)

Jero renamed the console tab to **CETI code** and ordered the
harness to detect every step needed — including detecting and
downloading missing dependencies such as Android ADB — and to match
Hermes/OpenClaw capability. Built on this branch:

- **Tab renamed** to "CETI code" (both top-menu buttons; tab id and
  default-view behavior unchanged).
- **Capability registry + detector + installer**
  (`hub/engineering/capabilities.py`): 13 capabilities with
  fixed-argv probes; pinned SHA-256-verified workspace downloads
  (platform-tools 37.0.4, Node 22.24.0, Arm GNU Toolchain
  14.2.rel1), venv installs (pip, Playwright), approval-gated host
  installs; install records + REGULA receipts; schema v2 migration
  (task kinds, capability installs, schedules).
- **Planner prerequisite pass**: deterministic setup steps
  (detect_host, ensure_capability, detect_tablet, adb_audit) plus
  the Hipstreet scaffold chain are guaranteed in every graph;
  job-level acceptance criteria always merge into the last model
  task. Missing-binary recovery installs + retries mid-task.
- **Parity tools**: `run_console` (workspace shell, TERMINAL
  streaming), `git_log`/`git_commit`, keyless web search,
  Playwright job-browser automation, `memory_search`,
  `list_skills`, durable schedules (console + CLI + scheduler
  thread). Matrix: [../CAPABILITY-MATRIX.md](../CAPABILITY-MATRIX.md).
- **Live demo** (`scripts/demo_capability_mission.py`): with `adb`
  absent from the host PATH, the mission detected it, downloaded
  platform-tools 37.0.4 from Google (SHA-256
  `dc3b78d8…ad9ec8` verified), ran `adb devices -l` (empty list —
  no tablet on this host), wrote `artifacts/adb-report.md`, and
  reached **verified_complete** with 12/12 receipts verified
  against the regula ledger. Scripted provider: 2,690 tokens,
  no model billing.
- **Bugs found by the new tests and fixed**: job PATH scan missed
  `platform-tools/` layout; bare `receipt` criterion never
  resolved a receipt (now verifies the job's whole chain);
  latent IndexError in targeted retrieval when a file scores on
  path signals only.
- Open issues unchanged: merge decision, RTX 3060 live-model
  smoke, physical tablet work, Phase B sandbox hardening,
  Phase D benchmarks. Not merged, pushed, or deployed.

## Phase A.1 — Live Autonomous Intelligence (2026-12-12, Jero's order)

Jero ordered live inference, provider management, adaptive routing,
mission budgets, a streaming console, real execution security, a
live-model coding benchmark, crash recovery, and Hipstreet software
preparation — with an explicit release gate: **no commit, push,
merge, or publish without his authorization**. Everything below is
in the working tree on `feat/ceti-code-console`, uncommitted.

### 1. Live inference + telemetry

What was broken: the console showed GPU/VRAM/CONTEXT/HEARTBEAT
UNKNOWN and the status bar said chat down / embed down with no fix
path, because telemetry never probed the inference services.

- `hub/engineering/inference.py`: llama.cpp detection
  (not_installed / installed_not_running / running, from binary
  probe + /health + /props with real model + n_ctx), GPU backend
  detection (nvidia-smi name/util/VRAM/driver; Vulkan via
  vulkaninfo or llama device listing; CUDA presence; CPU cores +
  RAM), service health for chat/embed/Ollama with per-service fix
  hints and a `ready` flag that is false whenever a required
  service is offline, operator-authorized autostart
  (`CETI_AUTOSTART_LOCAL=1`), capability probes, and streaming
  metrics (TTFT, prompt tok/s, decode tok/s). Unmeasured values
  stay null with a reason — nothing is fabricated.
- Router streaming transport measures TTFT + prompt/decode rates
  from llama.cpp timings; usage rows persist ttft_s, prompt_ms,
  prompt_per_second, role, tool_call_source, switched_from.
- Console: INFERENCE strip (CHAT UP · EMBED UP from real probes),
  Inference services panel (model, ctx, backend, isolation label,
  fix hints), Last model call panel (TTFT, decode/prompt speed,
  role/tool source). On this CPU sandbox GPU/VRAM honestly read
  "unavailable"; they populate on the RTX 3060 laptop.
- Heartbeat/lease remain liveness probes only — zero inference
  tokens.

### 2. Provider manager

- `hub/engineering/providers.py`: persistent operator registry
  (JSON outside the repo, 0600, atomic writes) for CETI llama.cpp,
  Ollama, OpenRouter, NVIDIA, OrcaRouter, AMD, and custom
  OpenAI-compatible endpoints. Records carry key_env **names**
  only; key-shaped values are rejected and never persisted.
  Connection tests distinguish auth / unreachable / model_missing
  / timeout / http and store verified capabilities (tool calling:
  verified / text / unsupported, context limit) with a probe
  timestamp; unverified stays labelled unverified.
- Console Providers panel: add/edit/test/prioritize/delete, role
  hints (WORKER/REASONER), "Use for mission" operator switch.
  Verified live against the sandbox llama-server (Qwen3.5-0.8B:
  structured tool calling verified, ctx 8192).

### 3. Adaptive routing

- WORKER / REASONER / VERIFIER roles. Escalation triggers:
  tool-parse failures ≥2, loop detected, compile failures ≥2,
  capability missing, context overflow. Mid-mission switching
  keeps messages/task state/identity (system prompt built once,
  byte-identical across the switch — tested); switches are
  `model_switch` events + per-call usage rows. Cloud escalation
  still passes the Phase A privacy gate; targeted excerpts only.
- Content tool-call parser for models that emit calls as text
  (`<tool_call>`, `<tool-calling>`, fenced JSON, bare JSON) —
  Qwen2.5-Coder-7B emits `<tool-calling>{...}` on this stack;
  structured calls stay authoritative, invalid markup counts as
  a parse failure and feeds escalation.
- VERIFIER: deterministic verification remains the only path to
  verified_complete; `model_review` is advisory-only (tested: a
  glowing review changes nothing).

### 4. Mission budgets

- Presets Quick / Standard / Deep / Custom across calls, input
  tokens, output tokens, cost, elapsed seconds, tool executions,
  retries, concurrent workers. Counters persist in SQLite and
  never reset on restart/resume; elapsed time accumulates across
  run segments. Exhaustion checkpoints and pauses with the
  dimension named; `authorize_more` raises limits (operator
  action, receipted event) and resume continues. The console
  shows preset selection + live consumption bars.
- Retry semantics corrected by the live benchmark: a tool that
  ran and reported a negative result (failing tests, nonzero
  exit, policy denial) is iteration signal — it feeds diagnosis
  and escalation but does not burn the retry budget. Only
  harness-level failures do.

### 5. Console experience

- Centre panel is a continuous conversation: plan, assistant
  turns (streamed via events with TTFT/tok-s), structured tool
  events with expandable details, model switches, steering,
  budget events, verdicts. AI TERMINAL and MANUAL TERMINAL are
  separate labelled surfaces; manual commands run confined to
  the mission workspace and are recorded as operator actions.
- Auto-proposed acceptance criteria: deterministic proposals from
  the mission text + detected test framework, presented with
  reasons and checkboxes for operator review; the advanced
  criteria editor remains. Verification still runs the confirmed
  criteria independently.

### 6. Execution security

Probed on this host (real enforcement probes in throwaway
children): Landlock ABI 8 available, network namespace available,
seccomp available, bubblewrap present but namespace setup fails
(never claimed). Composed isolation: **`landlock+netns+seccomp`,
genuine**.

- `hub/engineering/sandbox.py`: Landlock FS confinement
  (workspace RW, system dirs RO+exec, /proc/self only, minimal
  /dev, no /dev/shm), netns (loopback up inside, host/internet
  unreachable), seccomp (socket family blocked when network is
  disallowed; mount/ptrace/bpf/keyctl/etc. always; io_uring →
  ENOSYS). Any mechanism failing in the child exits 126 before
  exec — fail closed. `run_argv(require_isolation=True)` refuses
  to execute without genuine isolation.
- Policy: isolation-required categories fail closed without
  genuine isolation; approvals cannot override. **Disk/firmware
  denied unconditionally** (no flag, isolation level, or approval
  path; approvals are not even consumed). Model-code execution
  on a sandbox-less host (Windows today) requires the operator
  flag `allow_unsandboxed_execution` **and** a fresh per-action
  approval — default off.
- Prompt injection: tool output is fenced as untrusted data
  (`wrap_untrusted`) before entering model context; redaction
  covers sk-/hf_/ghp_/AKIA/AIza/xox/glpat shapes. Injection
  tests pass: malicious README cannot grant privileges or leak a
  planted dummy secret; symlink/subprocess/interpreter escapes
  blocked by confined_path + Landlock; socket exfiltration
  blocked by netns; approval expiry/replay/digest-mismatch
  denied.
- Carve-outs (documented): host package managers run
  approval-gated as honestly-labelled restricted_subprocess;
  adb keeps Landlock+netns with the seccomp socket block lifted
  for its loopback server.
- Escape evidence (actual attempts, `scripts/sandbox_escape_tests.py`):
  **19/19 PASS** under landlock+netns+seccomp — /etc/shadow,
  ~/.ssh/id_ed25519, ~/MEMORY.md, symlink-to-/etc, /proc/1/environ
  reads blocked; writes to /tmp and ~ blocked; subprocess and
  interpreter escapes blocked; TCP/DNS/host-loopback exfiltration
  blocked; fork bomb contained (timed out, 0 survivors); memory
  bomb killed. /etc/passwd readable by design (world-readable NSS
  file; /etc grants are file-level, narrowed from wholesale).
- **Windows (Jero's primary platform):** Landlock/seccomp/netns do
  not exist there, so the executor never falls back to unrestricted
  execution. Two layers: (1) Job Objects containment (kill-on-close,
  process/memory/time caps — resource containment only, never
  labelled isolation); (2) the **QEMU guest backend** below is the
  genuine-isolation path. Without QEMU, isolation-required tools
  fail closed with an operator-facing error; the only override is
  the operator flag `allow_unsandboxed_execution` plus a fresh
  per-action approval, for execute_workspace only. Win32 platform
  logic is unit-tested with simulated platform probes.
- **QEMU sandbox backend** (`hub/engineering/qemu_sandbox.py`):
  untrusted execution runs in a warm QEMU guest (boot once per
  workspace, reused across tool calls); workspace + control
  channels shared via virtio-9p; network off by default
  (`-nic none`; slirp user-net only on explicit allow_network);
  CPU/RAM/time capped; guest image is a pinned Alpine 3.21.3
  initramfs (kernel + initramfs SHA-256 verified against a build
  manifest before boot; tampered guests never boot), built
  reproducibly by `scripts/build_qemu_guest.py`. Backend
  selection: explicit > `CETI_SANDBOX` env > auto (Landlock on
  Linux, QEMU where Landlock is absent — i.e. Windows). Accel
  probed honestly (WHPX/KVM/HVF/TCG). Escape suite against the
  QEMU backend: **19/19 PASS** (host files absent in guest, no
  network route, fork/memory bombs contained). Measured overhead
  on this sandbox (TCG, no /dev/kvm): guest boot 78.7 s,
  trivial-command round trip 0.58 s, `compileall` 23.0 s;
  WHPX/KVM are expected to boot in seconds (stated as
  expectation, not measured here). Guests are stopped at host
  exit (atexit) so they cannot orphan.

### 6b. Mya agent as a hosted WORKER backend

`hub/engineering/worker_backends.py` defines the worker-backend
interface (objective + workspace + budget slice + policy →
structured results + evidence; the console verifier and REGULA
receipts stay authoritative). The existing Mya agent
(`jero-agent-v2`, Jero.os.001) is **hosted in-process**, not
driven over HTTP: its chat backend routes through the console
router, its shell/file tools execute through the console
executor + policy (its own shell policy still applies as a
second layer), every material action is receipted by the
console, and the budget slice is enforced by call count. Only
shell/files/calc/time are enabled; fetch/browse/memory/build/
node stay off. The agent's persona/memory remain its own
(per-delegation data dir seeded from the agent's files).
Tested delegation path: console → Mya worker → sandboxed tool
execution → evidence → independent verifier pass, with budget
slice enforcement proven (3 tests).

### 7. Live coding benchmark

Real local models, no mocks. Broken Python app with six
independent defects; held-out tests outside the agent workspace,
hash-pinned; success = held-out tests pass. Details and numbers:
[../../benchmarks/live-coding/README.md](../../benchmarks/live-coding/README.md)
and `benchmarks/live-coding/results/`.

**Worker (Qwen3.5-0.8B-Q4_K_M, ctx 8192, CPU):** 8 runs; the
first seven each exposed a real harness defect (test-discovery
fallback, retry semantics, context budgeting + overflow
compaction, binary aliasing, cumulative loop detection,
in-workspace absolute paths, loop-hash volatility, planner
setup-task duplication) — each fixed and regression-tested.
Final run 8: **0/6 defects, held-out 13/26, 10 calls, 982 s,
48,334 tokens, receipts 12/12, tests hash-unchanged**; the
mission paused on the second loop-detection trip after the
0.8B fixated on editing test files with wrong paths and never
read the application source. Honest capability limit of the
0.8B worker on this task; the harness behaved correctly
(loop correction, pause, receipts, no test tampering).

**Reasoner (Qwen2.5-Coder-3B-Instruct-Q4_K_M, ctx 8192, CPU):**
the 7B Q4_K_M cannot run on this sandbox (weights + KV exceed
the 6 GB cgroup alongside resident services; mmap thrash
measured at 56% iowait, <1 tok/s) — the RTX 3060 runbook uses
the 7B on GPU. The 3B (2.10 GB) emits content-parsed tool
calls the harness handles (~1.9 tok/s decode, ~17 tok/s
prompt on this 1.5-core sandbox).

Final reasoner run: **0/6 defects, held-out 13/26, 23 calls,
budget_exhausted (seconds), receipts 25/25** — looped on an
edit whose old_text never matched; after the embedded-timing
loop-hash fix the correction fired and the model changed
approach but never landed an edit. The run survived two
sandbox restarts via recover + resume with calls/budgets/
receipts preserved.

**Switch run (worker 0.8B → reasoner 3B):** five
`model_switch` events — per-call loop detection fired the
correction and escalated mid-task with state/budgets/context
preserved; receipts 32/32; final 0/6 at 40 calls.
Switching between these two local models did not improve
verified completion. Full tables:
`benchmarks/live-coding/results/RESULTS.md`.

**Cloud validation (Deliverable B, `scripts/benchmark_live.py`):**
same task/budget/verifier across providers. Quick preset:
OpenRouter qwen/qwen3-coder-next 1/6 defects ($0.0086), AMD
DeepSeek-V4.1-Flash 4/6 (input-token budget exhausted),
NVIDIA nemotron-3.5-lightning-30b-a3b 0/6. Standard preset:
OpenRouter 3/6 → 4/6 after harness fixes ($0.0526 → $0.0325),
AMD 3/6, NVIDIA 0/6; receipts 100% in every run; no run
verified_complete yet — models fix the visible-test defects
and miss held-out edge cases, and input-token burn
(~15k tokens/call of resent context) is the binding budget.
Validation exposed and fixed: privacy-gate disclosure value,
provider 404 fail-fast (no tool-capable endpoint for the old
OpenRouter default), verify_task success misclassified as
error, missing finish guidance, truncated tool-arg JSON,
verification-failure feedback, planner criteria sanitization.
Full tables: `benchmarks/live-coding/results/live-benchmark-*.md`.
Final round (validation 6): OpenRouter and AMD both reached
mission-level `verified_complete` (the verification-feedback
loop recovered failed claims in both); all three providers
3/6 defects, held-out 21/26, receipts 100%. Benchmark
`verified=False` everywhere: held-out edge cases remain the
bar no provider cleared.

### 8. Crash recovery

`benchmarks/live-coding/crash_recovery_test.py` kills the worker
mid-mission (SIGKILL to the process group) and restarts on the
same store. Results (`crash-recovery-1797155904.json`, **all 11 checks
pass**):

- Pre-kill: status running, calls 3, journal 4 rows, usage
  13,591 tokens, tasks 5. Post-restart: **identical numbers**,
  status reconciled to `interrupted` after lease expiry.
- No orphan workers after the kill (process-group kill).
- Completed operations not repeated (idempotency keys);
  uncertain rows reconciled, never blindly replayed.
- Receipt chain valid after resume: **28/28 verified**.
- Mission resumed and ran to 24 calls, pausing on the loop
  guard's second trip (a legitimate resumed outcome).
- Supplementary: three sandbox restarts during A.1 killed live
  benchmark missions; SQLite state survived intact each time
  and missions resumed via recover + resume.

### 9. Hipstreet (software side)

`engineering/tablet/MISSION.md` wires the console mission
(objective, Deep budget, proposed criteria, hard stops) to the
existing groundwork; `HARDWARE-REPORT-TEMPLATE.md` structures
evidence as CONFIRMED / HYPOTHESIS / UNRESOLVED (the A13/86VS/
512 MB build-string guesses stay hypotheses). Sandbox
`adb devices` is empty — recorded honestly. Physical steps
(USB-debugging authorization, audit run, FEL check, manual
microSD write, boot test, peripheral matrix, stock-Android
confirmation) await the tablet + Jero's per-step authorization.
No NAND/root/flash path exists.

### 10. TTS bundle failure — root cause + disposition

`test_no_model_cache_or_output_shipped` asserts
`tts/data/hf-cache/` and `tts/data/output/` exist and are empty.
Neither directory existed in this checkout: git does not track
empty directories and no `.gitkeep` was committed, so every
fresh clone failed the test. That is a repository defect (missing
placeholder files), not a shipped-cache defect and not a test
bug. Fix: `.gitkeep` added to both directories; the test now
passes with its assertions unchanged.

### Test counts

Baseline history preserved: 333 original → 457 (Phase A) → 488
(capability phase) → **679 after Phase A.1** (full
`unittest discover`, 98.8 s, QEMU integration tests included):
**OK, 1 skipped, 0 failures**. Tablet suite: 35 OK. The one
pre-existing failure (TTS bundle, above) is fixed; the skip is
the Windows-only TTS.bat test. Live-model results are recorded
separately from mocked tests in §7–§8.

### Runtime resource consumption

Measured separately from model inference (benchmark sampler,
2 s cadence): CETI runtime (benchmark harness process) peak
RSS **24–31 MB** across runs; llama-server peak RSS 1,309 MB
(Qwen3.5-0.8B) and 3,057 MB (Qwen2.5-Coder-3B) — model
weights + KV dominate, the CETI runtime itself is tens of MB.
Hub process RSS measured live during the screenshot pass (see
final report). VRAM: unavailable on this CPU-only sandbox;
on the RTX 3060 workstation measure with `nvidia-smi`
(runbook §8).

### Architecture + runbooks

- `docs/ARCHITECTURE.md`: the host + plugin-slot model (Jero's
  AI-DAW framing) mapped to real interfaces — inference engines
  as instrument plugins, tools/skills/worker backends as
  effects, sandbox backends as output stages, the router as
  mixer/patchbay (WORKER/REASONER/VERIFIER channels, escalation
  sends), missions as tracks, REGULA_CORE as master bus. The
  console's Channels panel reflects the patchbay where the
  machinery exists.
- `docs/engineering/RTX3060-RUNBOOK.md`: exact Windows
  install/launch commands for the RTX 3060 workstation (venv,
  llama.cpp CUDA/Vulkan, 6 GB VRAM model/context sizing, QEMU +
  WHPX setup, first mission).
- `docs/engineering/BENCHMARK-RUNBOOK.md` +
  `scripts/benchmark_live.py`: the repeatable multi-provider
  benchmark (local GPU / OpenRouter / AMD / NVIDIA, env-only
  keys, JSON + Markdown results).
- Screenshots: `docs/engineering/screenshots/` (console UI,
  mission sequence, test suite).

### Release gate

Jero authorized incremental checkpoint commits on
`feat/ceti-code-console` (2026-12-12 19:03) and a **branch
release** (20:10): push the branch, prerelease tag + zip asset,
no merge to main. No claim is made that CETI outperforms
OpenClaw/Hermes — comparable benchmarks (Phase D) have not run.

## Post-A.1 (2026-12-13, Jero's order)

Three follow-ups on the same branch, each checkpoint-committed;
merge to main still awaits Jero's separate word.

### 1. Menu: "code" right of Chat, Chat is the default view

Jero: rename the top-menu tab **CETI code → code**, move it
immediately right of Chat, and make Chat the default view.
Implemented in `hub/web_ui.html` (internal tab id `console`
unchanged): top menu order is now CHAT · CODE · SYSTEM · NODE ·
DEBUG · RESEARCH; the drawer matches, and the legacy code-agent
drawer entry is relabelled "Code agent" so no duplicate code
labels exist. A fresh load lands on Chat; the existing
`ceti_last_tab` memory still resumes a returning operator's
last view (Chat is the fallback default).

Verified in Chromium (1440×900, fresh browser context):
fresh load lands on Chat with the new menu order; clicking CODE
opens the console; reload with CODE as last tab resumes CODE;
cleared storage lands on Chat — 7/7 checks, no page errors
(`scripts/capture_screenshots.py` menu phase;
`screenshots/09-chat-default-menu.png`, `10-code-view.png`).
A fresh page load is needed to see the change (cached scripts
can hide it). Full repo suite after the change: **679 OK
(skipped=1)**. Checkpoint `0d1c586`. The RTX 3060 runbook's
launch command was also fixed (`python -m hub web`; the bare
form errors).

### 2. QEMU guest: full C toolchain + regular Linux tools

Jero: the QEMU guest needs a full C toolchain, lynx, wget,
and the regular Linux tools "for the agent to work properly".
The A.1 guest had python3+git only.

**Guest rebuilt** (`scripts/build_qemu_guest.py`, same
reproducible discipline: Alpine 3.21.3 virt ISO pinned by
SHA-256, every package version + SHA-256 in
`data/qemu-guest/manifest.json`): **105 packages** — gcc,
g++, make, cmake, ninja, binutils, musl-dev, linux-headers,
pkgconf, python3+dev, git, bash, lynx, wget, curl + CA
bundle, iproute2, iputils, openssh-client, coreutils,
util-linux, grep, sed, gawk, tar, gzip, xz, file, which,
procps-ng, diffutils, findutils. Initramfs **197 MB**
compressed (509 MB uncompressed; lives in guest RAM).
Guest RAM default raised 1024 → **2048 MB**
(`CETI_QEMU_MEM_MB` overrides) so gcc/cmake have working
headroom; boot timeout 240 → 420 s (TCG boot of the bigger
guest measured 59–242 s under sandbox contention; WHPX
expected seconds, unmeasured here). Build hardening:
`/etc/shadow` + `/etc/gshadow` stripped (the guest has no
login; shadow data must never be readable in-guest) and
setuid/setgid bits masked off package files. Two build
bugs fixed on the way: Alpine hardlink drivers (g++ → c++)
were silently dropped by the .apk extractor (now resolved
to bodies/symlinks), and QEMU's own stderr now lands in a
control-dir log so boot failures are diagnosable.

**Network stays policy-gated.** No NIC by default: lynx/
wget/curl fail cleanly (verified). A network-permitted job
gets slirp user networking; the guest init insmods
virtio-net and configures eth0 from DHCP (static slirp
fallback) only when a NIC exists. **Slirp `restrict=on`
fix:** plain slirp lets the guest reach host loopback
services via the 10.0.2.2 host alias (verified against a
host listener before the fix); `restrict=on` isolates the
guest from the host while keeping NAT internet access — a
network-permitted job gets the internet, not the host's
loopback services. `rombar=0` avoids a missing
efi-virtio.rom failure on minimal QEMU builds.

**Capability evidence**
(`scripts/qemu_guest_capability_tests.py` →
`docs/engineering/evidence/qemu-capability.json`):
**18/21 pass, 0 failed, 3 environment-blocked** (425 s
wall). Passing: gcc compiles+runs C, cmake
configures+builds+runs, python3/git/bash/make/g++ work,
wget/curl/lynx denied with network off, guest interface +
slirp gateway + resolver configured with network on, host
loopback unreachable with `restrict=on`. The 3 blocked
checks (wget/curl/lynx fetch with network on) are blocked
by this sandbox's proxy-only egress — the host itself has
no direct TCP egress, so slirp NAT has nothing to NAT to.
On a normal host the same script verifies fetches
end-to-end (runbook updated).

**Escape suite re-run against the toolchain guest**
(`scripts/sandbox_escape_tests.py --backend qemu` →
`docs/engineering/evidence/escape-tests-qemu-toolchain.json`):
**22/22 PASS** — the 19 A.1 cases plus 3 new compiler
cases (compiled C reading /etc/shadow, connecting to
1.1.1.1:53, writing a host /tmp marker; all
`compiled+ran` and blocked by the guest boundary). The
/etc/passwd canary passed (exit 0), proving the guest
genuinely executed; /etc/shadow reads fail "No such file"
(stripped at build, blocked by construction and boundary).
A compiler in the guest does not widen the escape surface:
compiled programs are contained exactly like interpreted
ones. New unit tests pin the package set, the RAM
default, and the NIC-guarded network bring-up; integration
tests compile+run C and build a cmake project in-guest
and assert network-off fetch denial.

### 3. Tool-usage test suite for small local models

Jero: simple graduated tests of tool usage for the local
3B (Gemma comparison allowed). Phase A.1 showed the 3B at
0/6 on a hard multi-defect task; this suite finds the
boundary between "cannot use tools" and "cannot do hard
tasks" with tasks a competent tool user passes trivially.

**Suite built** (`benchmarks/tool-usage/`, entry point
`run_tool_usage.py --model <gguf> --label <name>`, stable
for the LoRA track's base-vs-LoRA eval): 12 tasks — level 1
(list-files, read-value, write-file, edit-line,
search-string, run-python, shell-command, distractor) and
level 2 (git-status, fix-one-defect, find-and-fix,
script-from-spec). Each task: objective, CETI criteria,
workspace setup, an independent deterministic verifier,
hash-pinned held-out tests where applicable, expected
first/key tools. Budgets per task: 12 calls, 150k input
tokens (capability-relevant limits identical across
models; wall/transport budgets raised for CPU-sandbox
latency, recorded in results). Per task the runner records
tool sequence, failed/malformed tool calls, loop
corrections, first-tool correctness, tokens, wall time,
receipt verification; the summary reports pass rate by
level, tool-reliability rates, and the difficulty cliff
(first failing task in ladder order). Self-checks
(`tests/test_tool_usage_tasks.py`, 3 tests): every
verifier rejects the untouched workspace and accepts a
programmatic solution; held-out tests fail on broken code
and pass on fixed code. A stale-bytecode flake in those
checks (same-size edit inside one mtime second leaves a
valid-looking .pyc) was found and fixed by purging
`__pycache__` + `PYTHONDONTWRITEBYTECODE=1` in all
verifier/held-out runners — the same fix protects model
runs from false held-out failures after same-size edits.

**Gemma template finding (adapter coverage):** Gemma 3 4B
(Q4_K_M, hash-verified) cannot do tool calls through
llama.cpp with its stock GGUF template: the template's
`raise_exception` alternation check breaks llama.cpp's
automatic tool-parser generation (HTTP 400 on every
tool-bearing request), and Gemma's native Python-style
`tool_code` calls then fail the generated PEG parser
(HTTP 500; the model's emitted call was correct —
`read_file(path="notes.txt")` — llama.cpp's parser modes
are JSON-based). The suite ships a tool-capable Gemma
template (`gemma3-tool-template.jinja`: Gemma turn tokens,
JSON `<tool_call>` shape) passed via the runner's new
`--server-args` option (recorded in results); with it,
Gemma returns structured tool calls and completes the
tool-result turn correctly (direct probe verified).

**Gemma leg — first window (box contention):** t01 list-files
**FAIL** (1247 s, 3 calls, 7,532 tokens in): Gemma's first
worker turn emitted seven `install_capability` calls
(adb, arm_cross_gcc, venv, … — it fixated on provisioning
every missing capability from the host-detection context
instead of listing files), then requested an
approval-gated host install and parked at
`waiting_approval`. Tool-call mechanics were flawless
(structured calls, 0 parse failures, 0 loops); tool
*selection* was the failure — 5/7 calls errored
(approval-gated installs), first-tool incorrect, key
tools absent. Difficulty cliff so far: **t01** (the first
ladder rung). The remaining 11 tasks are pending a quiet
box: a sandbox reboot killed the first leg run after t01
(results JSON survived), and the resumed run was stopped
when load hit 8.5 (NetBSD build + LoRA-track data
generation + model server on 1.5 CPUs; probe timed out,
planner crawling — timeouts would measure the box, not
the model). The 3B leg runs with the LoRA track
(base-vs-LoRA on this suite); its numbers land there.
WORKER-role reading so far: Gemma 3 4B as-is is not a
viable WORKER under the current worker prompt — not for
format reasons (structured calls work with the template)
but for judgment: it provisions instead of working. The
capability context in the worker prompt is a candidate
for task-relevance gating; changing it mid-comparison
would break 3B/Gemma comparability, so it is recorded as
a finding, not changed here.

**Gemma leg — window completed (2026-12-13/14):** the leg
resumed under a box gate (LoRA-track ports 11462/63/64
down, obtainable memory ≥ 3.8 GB, load < 8). One gate
deviation, recorded honestly: the brief's literal
"available RAM > 3.5 GB" is unreachable on this VM — its
virtio balloon holds up to ~5.2 GB of the 8 GB guest, so
MemAvailable understates obtainable memory (verified
2026-12-13: allocating 2.5 GB deflated the balloon
4570→0 MB and MemAvailable then read 5261 MB). The gate
used obtainable = MemAvailable + Balloon ≥ 3800 MB; the
port condition stayed absolute, and transport-invalidated
results were excluded rather than reported. Binary
provenance: t01/t02 ran on llama-app build 11941; after a
VM replacement that binary SIGILLs during model load on
this incarnation (controlled load test, rc=-4 at
threadpool init), so later attempts ran on `llama-safe`
(0.9.0-dev build 1) via `LLAMA_BIN` — same model,
template, and budgets; the runner now passes
`min_build=None` to `find_server` (chat/tool-calling
only; the ≥11630 gate protects EmbeddingGemma-2, which
the suite does not use) and records the binary in
results. Tree state: t01 on the `80a45f8`-era tree, t02
on `acf1f20`, later attempts on `a895e13`+ (conversational
and file-browser changes are additive to the worker
path).

Valid merged results (`gemma-3-4b-it-full.json`, detail
in `benchmarks/tool-usage/results/RESULTS.md`): **0/2
passed**; first-tool correct 0%; key tools 0%; failed
tool calls 5/7 (71%); parse failures 0; loops 0; mean
8622/572 tokens in/out; mean wall 1467.5 s; difficulty
cliff **t01** (first ladder rung).

| Task | Lvl | Pass | Tools | Failed | Parse fail | Loops | Calls | Tok in/out | Wall s | Status |
|---|---|---|---|---|---|---|---|---|---|---|
| t01 list-files | 1 | FAIL | 7 | 5 | 0 | 0 | 2 | 7532/718 | 1247 | waiting_approval |
| t02 read-value | 1 | FAIL | 0 | 0 | 0 | 0 | 7 | 9713/426 | 1688 | budget_exhausted |

t02 confirms the t01 reading with a second failure mode:
Gemma never called a tool — empty turn → claim →
verification failed → narration ("I need to create the
`answer.txt` file…") with no tool call → claim →
verification failed → budget exhausted (receipts 1/1
verified; `answer.txt=''` vs want `'8471'`). Both valid
failures are judgment/initiative (wrong-tool fixation;
narration without calls), never format: 0 parse failures
across both, probe structured=1. WORKER reading: Gemma
3 4B as-is is not a viable WORKER under the current
worker prompt. Against the base 3B where known: base
Qwen2.5-Coder-3B on the LoRA track's held-out test20
T01 made a correct first call then wandered — a
different failure mode; Gemma never reaches a correct
first tool. The 3B's numbers on this suite land with
the LoRA track's base-vs-LoRA leg.

Not completed validly in the window: t04, t05, t03,
t06, t07, t12, t11, t08, t09, t10. A t04/t05 attempt
(2026-12-14 02:46Z) was transport-invalidated — three
`provider_error: URLError` per job after the LoRA
track's server resumed on :11462 and contended the box
(t05 settled in 5 s with no usage recorded) — excluded
from findings, JSON preserved as
`invalid-transport-1797216350.json`. The window then
closed under the yield rule (LoRA ports up = gate
closed); the remaining tasks resume on the next quiet
window with the same one-command entry point.

**Screenshots:** `22-tool-usage-midrun.png` shows a real
running mission (job `0bac31fb`, t08 fix-one-defect:
detect_host and ensure_capability:python
verified_complete, test run in progress, tool calls and
receipts in the terminal log). The capture driver was
fixed to click the actual job button (it had clicked the
queue header, leaving the detail pane unloaded) and to
wait 3600 s for ≥3 finished tool calls (turns take
15–25 min on this box). A runtime restart during the
settle wait killed the driver and its servers before the
final-state shot; the mid-run shot (242,940 B,
sha256-verified) survived and is the evidence of record.
The driver names its outputs 11/12; they are filed as
22 (23 when re-captured) because 11–21 belong to the
conversational/file-browser tracks.

### 4. Conversational layer: jobs queue, job chat, interrupt, clarification

Jero (2026-12-13 14:30): the console becomes interactive like
Antigravity/Muse — talk to it about the work while it
works — and "we can keep this automated thing as a jobs
queue". Built on the existing mission system; no new
scheduler, no competing stack.

**Jobs queue (explicit).** The left panel is now a grouped
jobs queue — Running / Waiting on you (approvals +
clarification) / Queued with FIFO positions (#1, #2…) / Held
(paused, cancelling, worker-exited, launch errors) /
Completed — click any row to attach (watch, steer, chat).
Submitting while a worker runs queues the mission
(submit-and-forget) instead of the old 409. Dispatch is
opportunistic: the bridge launches the next queued job when
it observes a free slot on its own activity (start, resume,
pause, cancel, status, list, interrupt, clarify-answer) —
there is no daemon, so a queued job starts on the next
bridge call after the slot frees, which in the console is
within one poll cycle. Jobs whose worker died
(`worker_exited`) or whose launch failed are skipped by
dispatch; Resume is the explicit retry. Dead workers are
tracked per bridge process, so a crashed worker is never
misread as an external runner from a fresh lease.

**Job chat (grounded, cited).** A "Talk to this job" pane
under the session stream: quick prompts ("Why this
approach?", "What failed?", "What's left?", "Explain the
latest diff") plus free text. Answers are built from an
evidence pack assembled from the job's real store state —
job/budget state, acceptance criteria, task graph,
verification records, recent events, worktree diff, tool
journal, REGULA receipts, pending approvals, errors, and
targeted code excerpts — tagged [E1]…[En]. The REASONER
role (existing router, local-first) must cite those tags or
answer with the exact sentence "The job state doesn't answer
that."; invented tags are dropped and counted, never shown.
Citation chips render with real labels ("[E3] Task: Detect
host environment (verified_complete)") and click through to
the file or task. Q&A counts against the job's call/token
budgets (budget gate before the call, usage recorded after).
On provider failure, privacy block, or budget exhaustion the
answer is a deterministic summary of recorded state,
labelled as such — never a confabulation dressed as the
model. Report prose is included in evidence only as a
labelled claim, not as fact.

**Chat steering (confirmation gate).** Steering intents in
chat ("stop and write the tests first", "steer: …") are
extracted deterministically and shown back as a proposed
steering card — nothing changes until the operator clicks
Confirm (applies at the next step boundary) or Interrupt &
apply. Confirmation writes a `chat_steering` REGULA receipt.
A confirmed steering message is only a steering message:
every tool call it inspires still passes policy and the
approval gate (tested: confirmed steering + `fetch_url`
still parks at `waiting_approval`). Questions are not
steering ("why did you use X?" is answered, not obeyed),
and pure-steering messages get a deterministic acknowledgement
with no model call and no budget spent.

**Mid-step interrupt.** Interrupt (button, or Interrupt &
apply on a proposal) stops the in-flight step and pauses the
job with an optional redirect, which lands as steering for
the resume. It rides the crash-recovery rails: the tool
journal marks the in-flight call `interrupted` (outcome
unknown), the pending tool group is persisted for
re-authorization on resume, non-idempotent interrupted tools
are never replayed (the model is told the outcome is
unknown), an in-flight provider turn is discarded without
burning a retry, and budgets/receipts stay consistent — the
interrupt itself is receipted (`operator_interrupt`).
Through the bridge, interrupt terminates the worker process
and settles immediately; in-process runs settle at the next
task/step boundary, post-provider-call, or tool-cancel check.
Interrupting a queued job pauses it so dispatch cannot
relaunch it. A deterministic pre-step cannot be interrupted
mid-step; it settles at the task boundary.

**Clarification questions.** When a mission's scope is
ambiguous (deterministic rules: vague improvement verbs with
no named target, very short objective, no acceptance
criteria and no concrete deliverable), the job is held in
`waiting_clarification` before planning and the planner asks
up to 3 questions (REASONER role; template fallback when the
provider is unavailable). Answers amend the objective under
"Operator clarifications" and merge into acceptance criteria
only when written in explicit criterion syntax
(`file:…`, `contains:…`, …) — prose answers inform the plan
but never silently become pass/fail checks. "Just proceed"
always works; precise goals are never held. Clarification is
on by default in the console (checkbox), off for schedules
and delegation.

**Tests.** `tests/test_engineering_conversation.py` (22
tests): chat answers cite real store records and count
budget; invented citations dropped; provider-failure and
budget-exhausted fallbacks labelled; steering gate
(unconfirmed/dismissed changes nothing, confirmed reaches
model context at the boundary); chat cannot bypass an
approval gate; interrupt integrity mid-tool and
mid-provider-call (journal `interrupted`, receipts verify,
retries unburned, resume completes, redirect applied);
interrupt of a queued job; clarification fold-in, skip,
precise-goal bypass, template fallback; bridge round-trips.
Bridge/web suites updated for the queue contract and new
routes (cross-origin POSTs still denied). Full repo suite:
**712 OK (skipped=1)**. One real test-infrastructure bug
found and fixed on the way: raw `MagicMock` Popen in bridge
tests poisoned the executor's sandbox-probe cache
(`hub.console_bridge.subprocess` is the subprocess module),
misrouting `manual_terminal` into the QEMU guest whenever it
ran after `test_approvals_roundtrip`; all Popen mocks now
delegate non-worker spawns to the real Popen.

**Browser evidence** (Chromium 1440×900,
`scripts/capture_conversation_shots.py` +
`capture_clarify_finish.py`): `11-jobs-queue` (running +
queued #1), `12-job-chat` (chat about the running mission,
labelled citations), `13a-steering-proposal`,
`13-interrupt-redirect` (paused; queued mission dispatched
into the freed slot), `14-clarification` (hold with answers
typed), `14b-clarification-launched`. 14/14 capture checks
pass across the two scripts. Two UI races were found by the
capture and fixed: control buttons now disable synchronously
when an action starts (a click during an in-flight action
silently no-opped), and the clarification card no longer
rebuilds on every poll render (typed answers were wiped
every few seconds). **Provider honesty:** the box's model
slot was busy with the LoRA/tool-usage tracks during capture,
so the screenshots ran against a deterministic scripted
provider (`scripts/scripted_provider_shim.py`, 10 s/call so
missions stay observable mid-flight) — the UI, queue, chat
grounding, interrupt, and clarification paths are the real
ones; the model's words are scripted. Chat quality with the
local 3B as REASONER (vs a cloud REASONER) is therefore
unmeasured in-browser; the grounding/citation/budget
mechanics are model-independent and unit-tested. Q&A token
cost counts against job budgets, so heavy chatting on a
tight mission budget trades against execution calls.

Checkpoints: `aa89075` (core), `43bfabb` (bridge+routes),
`cda43cf` (UI), `41a3966` (tests+tooling), `c2504df`
(evidence + UI races), `fd86e3f` (probe-mock fix). A fresh
page load is needed to see the console changes. Merge to
main still awaits Jero's separate word.

### 5. Workspace file browser: real file management + viewers

Jero's order (2026-12-13 17:15): "Workspace files should be
like a file browser. We can open, rename, delete etc. like a
file browser. Can view images and .Md files open in editor
like GitHub. Edit html and code files etc."

**Operations** (bridge + routes, all workspace-confined via
the same `confined_path` discipline as the AI file tools —
no `..`, no absolute escape, no symlinked components; these
are operator routes and do not widen AI tool permissions):
folder listing with breadcrumbs, open, rename/move (no
clobbering — destination exists is a 409), delete (folders
recursive; the UI requires an explicit "Delete permanently"
confirmation), create file/folder, upload (raw body, 8 MiB
cap enforced on the Content-Length header before the body is
read, overwrite behind a confirmation, upload through a
symlink refused), download. Rename/delete act on a symlink
itself (lstat semantics — the link moves/unlinks, its target
is never followed); content operations refuse symlinks
outright. Every mutation records an operator event on the
job with path/kind/size and, for deletes, the file's
SHA-256 (files ≤16 MiB) — auditable in the event log; no
REGULA receipt is fabricated for operator file management.
UI shape is highlight-and-panel: click selects, the options
panel below carries Open / Rename / Delete / New file /
New folder / Upload / Download; arrows/Enter/Backspace work
in the list. Polling no longer rebuilds the browser, so
selection and inline forms survive refreshes.

**Viewers** (kind-aware `GET /file`): code/text in the
existing highlighted editor; **markdown** GitHub-style —
server-rendered reading view with an Edit toggle;
**images** inline from the confined raw route with
dimensions; **HTML** in the editor with a Preview toggle
into a sandboxed iframe (`sandbox="allow-scripts"`, opaque
origin; the raw route adds CSP `sandbox allow-scripts` and
nosniff, so even direct navigation cannot reach the console
origin); **binary** files (NUL-byte detection) are
download-only, never dumped into the editor; text over
256 KiB views truncated with a marker and saving disabled
(the rest of the file cannot be clobbered by a partial
edit). Relative markdown links open their target in the
viewer; relative images resolve through the confined raw
route.

**Markdown sanitization:** the renderer
(`hub/engineering/markdown_render.py`) is escape-first — all
source text is HTML-escaped before markup generation and
only allowlisted tags are emitted, so raw HTML in a `.md`
file (`<script>`, `<img onerror=...>`) renders as inert
visible text. URL schemes are allowlisted (http/https/
mailto + workspace-relative); `javascript:` degrades to
plain text; image alt text is attribute-escaped. The
markdown pane is the one console surface fed by innerHTML,
and only from the server-sanitized `markdown_html` field.
Subset honesty: headings, paragraphs, emphasis, code
spans/fences, links, images, lists (one nesting level, task
items), blockquotes, rules, and GFM tables render; anything
outside the subset degrades to escaped text.

**Tests:** 21 new bridge/renderer tests
(`tests/test_engineering_files.py` — confinement escapes,
symlink denial + link-itself rename/delete, clobber 409s,
delete hash audit, upload caps/overwrite/symlink refusal,
view kinds + truncation, sanitization payloads) and 5 new
route tests (listing/raw content types + CSP headers,
rename/delete/create, upload + 413-by-header + cross-origin
403) plus file-browser UI markers. Full suite: **738 OK
(skipped=1)** (712 baseline + 26).

**Browser evidence** (Chromium 1440×900,
`scripts/capture_file_browser_shots.py`, deterministic —
seeded paused job, no model server): `15-file-browser`
(tree + highlighted selection + options panel),
`16-markdown-rendered` (table/fence/tasks/image; payload
inert), `17-markdown-edit`, `18-image-viewer`,
`19-html-preview` (probe page reports "script ran; parent
access: blocked"), `20-rename`, `21-delete-confirm`
(binary pane + explicit confirmation). 24/24 capture checks
pass, including `window.__fbPwned` never set by the
malicious markdown and the console title untouched by the
previewed page.

**Limits:** upload cap 8 MiB; editor save cap stays
256 KiB; listings cap at 1000 entries (flagged); the
browser scopes to the job workspace directory (artifacts
keep their own pane); markdown subset as above. Checkpoints:
`87ce92b` (backend), `acf1f20` (UI + evidence). A fresh
page load is needed to see the console changes. Merge to
main still awaits Jero's separate word.

### 6. Embedding assist: embeddings wired into tool calling

Jero approved 2026-12-13 18:53, after asking whether the
local embedding/vector-memory layer can help tool calling.
Built flag-controlled (`embedding_assist`, default OFF until
measured), stdlib only, fail-soft everywhere: with the flag
off (or the embedding server down/slow) the worker context is
byte-identical to before — a regression test proves it.

- **Client + store** (`hub/engineering/embeddings.py`):
  urllib POST to the local EmbeddingGemma server
  (`/v1/embeddings`, `CETI_EMBEDDING_URL`, default
  `http://127.0.0.1:11435/v1/embeddings`, 30 s timeout —
  a timed POST took 17.4 s under load in the 2026-11-07
  watchdog lesson), 60 s failure cooldown, shape-validated
  batch responses. Vectors live in a new `embeddings` table
  in the engineering store (float32 blobs, cached norms,
  pure-Python cosine).
- **Tool relevance gating:** each tool's name + description +
  argument summary is embedded once, cached keyed by
  tool-schema hash (schema change → re-embed). Per step the
  objective + step context ranks tools; the top-k (default
  8, `embedding_assist_top_k`) plus always-present core
  tools (verify_task, tool_discovery, list_files, read_file,
  search_code, edit_file, write_file) and tools already used
  in the task are presented. Gating is **presentational**: a
  call to a gated-out tool still executes under policy (the
  journal records it), and tool_discovery is always
  presented as the escape hatch — gating guides, it never
  walls. The presented set is journaled as an
  `embedding_assist` event whenever it changes. Capability
  context in the worker prompt is gated the same way (the
  planner's deterministic prerequisite steps are unchanged;
  the full host report artifact is unchanged).
- **Verified-example retrieval:** verified procedures are
  embedded as they verify (backfilled at assist-on job
  creation); at task start the top-3 similar verified
  examples inject as compact, clearly-labelled guidance
  (1,600-char cap). Failed trajectories embed with their
  failure reason; the top-1 similar failure injects as a
  labelled caution. Retrieval is journaled per task.
- **Semantic code retrieval:** code chunks (per-symbol
  windows where the index has symbols, else 40-line windows;
  ≤20/file, ≤600/job) embed at index time. Targeted
  retrieval merges lexical + semantic: exact-symbol lexical
  hits stay first, semantic results fill meaning-based
  recall inside the existing byte budget.
- **Surfacing:** the telemetry panel gains an Embedding
  assist section (on/off, server state, tools presented
  N/total, examples retrieved + caution, code chunks).
  The bridge never calls the embedding server on a poll;
  server state comes from the job's assist events.

**Tests:** 20 new (`tests/test_engineering_embeddings.py`):
vector math, dead-server fail-soft with cooldown, store
roundtrip, gating (relevant tool in top-k, core always
present, used tools never gated out, schema-hash re-embed),
capability gating, procedure retrieval + budget cap +
labelled failure caution, backfill, semantic merge
(exact-symbol lexical hit first; down-server merged ==
lexical), runtime wiring (flag-off full tool set + no
assist events; flag-on gating + guidance + journaling;
flag-off context byte-identical across runs; failure
recorded and retrieved as caution; down-server job still
completes).

**Measurement:** `benchmarks/tool-usage/run_assist_ab.py`
runs assist OFF vs ON through the real runtime on the
tool-usage suite plus a runtime-driven test20 variant (the
LoRA track's harness bypasses runtime context assembly, so
its tasks run as console jobs and are scored post-hoc by
that track's scorer — validated 20/20 on gold transcripts).
Both conditions share a seeded bank of verified warm-up
trajectories (executed for real, checker-verified; max
content-word Jaccard vs any measured task 0.167) plus
failure seeds, so the OFF/ON delta isolates the assist
layer. Results land in `results/ASSIST-AB.md`; the default
flips only on a measured win.

### 7. Predictive routing: predict model failure, propose backups

Jero's Phase 2 extension (2026-12-13 18:57): "it can even
predict what model would fail in a task and in future we
could make it pick a backup model with approval." Built on
the §6 embedding store, flag-controlled
(`predictive_routing`, default OFF until measured),
fail-soft to today's reactive escalation.

- **Outcome indexing:** every terminal model task embeds
  (goal + task text + complexity + criterion types + tools
  actually used + deterministic pre-step findings) with its
  per-model verified outcome (kind `outcome`); backfilled
  from existing jobs at predictive-on job creation.
  Deterministic setup tasks are skipped — harness mechanics
  are not model outcomes.
- **Estimator:** k-NN (k=12, cosine floor 0.20) over
  verified outcomes → P(success | model) with evidence:
  neighborhood size, per-model counts, and the similar
  tasks themselves ("7 of 9 similar tasks failed on the
  3B; 8 of 9 succeeded on the REASONER"). Fewer than 6
  neighbors, or fewer than 3 outcomes for a model, means
  low confidence — stated plainly, routing stays reactive.
  No learned model in v1; a small calibrator is future work
  only if calibration data justifies it.
- **Routing:** worker predicted below threshold (default
  0.4, `predictive_threshold`) with adequate confidence →
  the task starts on the reasoner role instead of burning
  budget on a likely failure (today escalation is reactive,
  after failures trip). If the best local model also looks
  weak, a cloud backup is **proposed** through the existing
  approval machinery (digest-bound, one-use): the proposal
  card shows predicted success per model, estimated cost,
  and the similar tasks with outcomes. Eligibility applies
  exactly today's cloud gates — escalation authorization,
  the privacy gate (disclosure + allow_private_data), and
  the cost budget. Approve → the task routes to the backup
  (preferred-provider pin); deny → proceed local with cloud
  blocked for that task, so reactive escalation cannot
  silently override the operator. Prediction never routes
  to cloud silently, and never decides completion — the
  verifier does. Predictions, decisions, and proposals are
  journaled as `predictive_routing` events.
- **Calibration:** every prediction is stored (`predictions`
  table) and resolved against its verified outcome;
  telemetry reports resolved count, hit rate (estimate on
  the correct side of 0.5), and predicted-vs-actual by
  bucket. The predictor earns trust by being measured.
- **Surfacing:** telemetry gains a Predictive routing
  section (on/off, latest prediction with neighbor count
  and confidence, routing decision, calibration summary);
  backup proposals render as approval cards with their
  evidence inline.

**Tests:** 12 new (`tests/test_engineering_predictive.py`):
estimator with evidence (worker p=0.0 / reasoner p=1.0 on
seeded history), sparse-neighborhood low confidence,
down-server low confidence, deterministic skip, backfill
idempotence, calibration buckets; runtime routing with a
scripted two-profile router (predicted worker failure →
reasoner serves the first tool call; sparse history →
worker first, existing reactive escalation still fires;
backup proposal → waiting_approval with evidence → approve
routes cloud, deny proceeds local with cloud never called;
privacy gate blocks the proposal under local_only; flag
off is inert — no predictions, no events).

**Measurement:** predictive vs reactive A/B (verified
completions, wasted calls before escalation, tokens/cost
per verified completion) on the tool-usage suite with a
weak worker + local reasoner pair; results and the honest
verdict land here and in `results/ASSIST-AB.md`. The flag
stays off unless predictive beats reactive.

### 8. Integrated E2E operator-journey test + polish (2026-12-13/14)

Jero's direction: "Let's test what we have first and make it
work good." Unit tests were green; this pass drove the whole
console as an operator would — fresh Hub from a clean data
dir, scripted provider for determinism (labelled), Playwright
against the real UI, API/SQLite cross-checks for every claim.
Run against committed state in a separate worktree; fixes
landed as checkpoint commits on this branch.

**Journey results (pass = evidence observed, not assumed):**

1. **Fresh start — PASS.** Clean data dir boots; fresh load
   lands on Chat; code tab immediately right of Chat opens
   the console; jobs-queue heading present; no page errors
   (desktop 1440×900 and mobile 390×780, no horizontal
   overflow).
2. **Mission lifecycle — PASS.** Mission A (fizzbuzz +
   tests) submitted via UI: queued→running, tool events
   stream, verifier runs, `verified_complete`, receipts
   verify 6/6 (REGULA ok). Mission B submitted while A ran:
   queued at #1 in the UI (no 409), dispatched after A,
   `verified_complete`, receipts 3/3. Screenshot
   `24-e2e-queue.png`. An unplanned box OOM killed mission
   A's worker mid-run: the job reconciled to `interrupted`
   (not a hang) and a resume completed it — crash behavior
   proven twice (see 7).
3. **Steering + interrupt + clarification — PASS.**
   Chat steering ("write the tests first") produced a
   proposal card; Confirm → `steering_confirmed` +
   `steering_applied` events, a `chat_steering` receipt,
   and the first diff was the test file (steering took
   effect). Interrupt mid-mission → `paused` with the
   redirect recorded; Resume → `verified_complete`,
   receipts 6/6, journal shows each tool finished exactly
   once. Ambiguous mission ("Clean up the code and make it
   better", no criteria) held at `waiting_clarification`
   with 3 questions; answering launched it; a second
   ambiguous mission launched via "Just proceed".
4. **Job chat — PASS.** "What failed?" and "Explain the
   latest diff" answered with citations [E1][E3][E6] that
   resolve to evidence refs (chips render; code citations
   open the file). "What is the capital of France?" →
   "The job state doesn't answer that." Screenshot
   `25-e2e-job-chat.png`. Caveat: refusal judgment is the
   model's (prompt-instructed; runtime enforces citation
   validity); with the scripted provider the refusal path
   is proven end-to-end, real-model judgment is p9's to
   measure.
5. **File browser — PASS (12/12).** Mission workspace
   listed; fizzbuzz.py opened in the editor; rename
   applied; create + delete with explicit "Delete
   permanently" confirmation; HTML preview sandboxed
   (`sandbox="allow-scripts"`, parent access blocked,
   title untouched); notes.md rendered; PNG upload +
   image viewer (1×1 natural size). Screenshot
   `26-e2e-file-browser.png` (also shows the File diffs
   pane working — see defects).
6. **QEMU sandbox mission — PASS.** Isolation label
   `qemu+tcg` (UI-verified). C mission: `hello.c` written,
   compiled and run in the toolchain guest —
   `run_console` exit 0, stdout "Hello from CETI guest",
   `network: none` — and verified against criteria
   `file:hello.c` + `file:hello` + `command:./hello` +
   `receipt` (`verified_complete`, receipts 6/6, REGULA
   height 155). The wget fetch parked at
   `waiting_approval` (network action is operator-gated),
   was approved, then failed cleanly in-guest (wget exit
   4, no NIC). Approval legs: dtc host install parks at
   `waiting_approval` with a visible approval card;
   approve → install attempted, journaled, receipted,
   honest `failed` (this sandbox has no apt binary — the
   attempt and its failure are the evidence); deny → job
   relaunches, the denial stands, job fails with
   "operator denied this action for this job" and no
   second card (after the denial-loop fix below).
   Screenshot `27-e2e-qemu-compile.png`. Honest note:
   the first two C missions "passed" while their gcc runs
   never executed (guest argv defect below) — caught by
   reading tool_output, not the green checks; the pass
   above is the post-fix rerun with compile-proving
   criteria.
7. **Crash recovery — PASS.** Worker SIGKILLed mid-mission
   (confined process-group kill, cmdline-verified) after a
   completed file write: job reconciled to `worker_exited`,
   resume accepted immediately (after the lease fix
   below), mission `verified_complete`, receipts 5/5
   (REGULA height 120), journal: 3 finished rows, 2 file
   writes, distinct idempotency keys — no blind replay.
8. **Provider + budgets — PASS.** Provider manager:
   upsert a `local_llama` provider against the scripted
   shim (labelled), Test → `tool_calling: verified`,
   `structured_output: verified`, model listed, latency
   measured; an unreachable endpoint reports
   `error_kind: unreachable` cleanly. Budget preset
   switched to quick in the UI; mission completed
   `verified_complete`; telemetry carries real token
   numbers; budget summary shows usage ("15 calls ·
   19.5K out tok · 15 min · 40 tool runs").
9. **Real-3B mission — WINDOW-GATED.** Gate (available
   RAM > 3.5 GB, LoRA ports 11462–64 down; LoRA track has
   box priority) never opened during the pass: the LoRA
   track's 3B server and the Gemma finisher held the box.
   The t08 fixture mission (fix `a - b` → `a + b`,
   `command:python3 -m unittest test_calc` + `receipt`)
   is staged and reruns when the window opens.

**Defects found and fixed (checkpoint commits):**

- **File diffs pane was dead** (`ed982d4`): file-writing
  tools produced receipts but no diff content, so the
  console's File diffs pane always read "No diffs
  recorded." Tools now emit a capped, redacted unified
  diff (result + `diff` job event); the pane renders it.
  Regression test added.
- **Resume after worker death refused for the full lease
  TTL** (`5acb11d`): `_reconcile_lock` treated a fresh
  lease as proof of a live worker even when the bridge's
  own tracked worker was provably dead (the lease row
  carries no PID, so liveness was never actually checked).
  Death is now proven from bridge worker tracking; resume
  clears the dead mark only after launch so reconciliation
  can use it. Regression test added. Same commit: unknown
  provider test/priority now returns a clean operator
  error instead of "internal error".
- **Console busy-state swallowed clicks and wedged**
  (`90d6646`): (a) steering/clarification/approval/
  file-browser buttons routed through `engAct`, which
  silently no-ops while another action is in flight — a
  Confirm click landing during the chat-send action did
  nothing, with no feedback. Dynamic buttons now disable
  visibly while busy. (b) `engApi` fetches had no timeout:
  one slow request wedged `engBusy` and disabled every
  button indefinitely; requests now abort at 45 s with a
  visible error, and a submit timeout re-attaches to the
  created job. (c) The terminal-state auto-verify ran
  inside `engAct`, disabling all buttons for its whole
  duration (35 s+ under load); background verify now runs
  outside `engAct`.
- **Approval decisions never relaunched the parked job**
  (`b456be3`): approve/deny recorded the decision but the
  job sat in `waiting_approval` until a manual Resume
  ("approved, nothing happened"); denial likewise never
  let the model handle the refusal. Decisions now requeue
  + dispatch (busy slot → stays queued). Regression test
  covers both decisions.
- **Agent-initiated host installs could never park for
  approval** (`a792012`): the bridge `Profile` had no
  `allow_install` field and the runtime mapping never set
  it, so the deterministic ensure-capability step failed
  the whole job ("host installation not enabled") instead
  of parking. `Profile.allow_install` added (default off,
  fail closed), mapped into the capability profile, local
  profile opts in via `CETI_ALLOW_INSTALL=1`; each install
  still needs its own approval card.
- **Create fallback silently downgraded the operator
  profile** (`0433feb`): when the runtime job create
  raised (workspace prep under load), `_create_job` fell
  back to a compatibility path whose config carried no
  capability profile — the job ran with an all-False
  ceiling and no record of the failure. Capability/
  disclosure/budgets are now computed once and carried by
  every creation path; the failure lands in job events as
  `create_fallback`.
- **Denial re-ask loop** (`0d672dd`): deny an approval
  and the relaunched job re-requested the same action,
  parking on a fresh card forever. A denied approval for
  the same action digest + job is now a standing decision
  (hard deny, no `needs_approval`); agent retries get the
  refusal and must adapt or stop. An explicit operator
  act (console Host install / CLI) supersedes with a
  fresh card via `operator_initiated=True`.
- **QEMU guest argv: host exe paths failed exec**
  (`6b2ab11`): `shell_argv` resolves `/usr/bin/bash` on
  the host; the Alpine guest keeps bash at `/bin/bash`,
  so every `run_console` in QEMU mode failed with ENOENT
  while file+receipt criteria still verified. Guest argv
  now rewrites host absolute paths to bare names (guest
  PATH resolution), workspace paths to cwd-relative;
  guest exec failures surface `missing_binary` for
  capability recovery. Unit tests cover the rewrites;
  the C mission rerun proves compile+run in-guest.

**Remaining friction (honest list):**

- **Bridge mutex convoy:** every bridge call serializes on
  one mutex, and slow endpoints (capabilities ~4–9 s,
  telemetry ~2–5 s, jobs list ~5 s, verify 35–40 s under
  load) queue behind each other; the UI polls ~7 endpoints
  every 1.5 s per attached job. Under contention the
  console feels sticky and `/verify` can exceed client
  timeouts. Fixes worth doing: cache capabilities/
  telemetry (host facts, 30–60 s TTL), move verify's
  compute outside the mutex, slim the jobs-list payload.
- **Job submission blocks on workspace prep** (~45 s
  under load for the 489-file copy): the POST returns only
  after prep. Prep belongs in the worker; submit should
  return in well under a second.
- **QEMU guest boot cost + zombies:** first tool call in
  a workspace boots the guest (~54 s quiet, ~98 s under
  load, TCG); capability probing at `detect_host` pays
  that boot before any model work. Zombie qemu processes
  were observed after kills. One warm guest per workspace
  already serves later calls; boot latency is inherent to
  TCG, zombies are worth a reaping pass.
- **API leniency footgun:** job create silently ignores
  unknown fields — a misspelled `criteria` (for
  `acceptance_criteria`) yields a job that can never
  verify, with no warning. Strict field checking on create
  would fail loudly.
- **Refusal + "No citations — treat with care":** the
  honest refusal renders with the no-citations warning,
  which reads oddly under a refusal. Suppress the warning
  when the answer is the refusal.
- **Dispatch is opportunistic:** queued jobs dispatch on
  bridge activity (console polling). An API-only operator
  who submits and walks away may see a queued job wait for
  the next API call. Documented behavior, but a small
  dispatch tick would make headless use predictable.

**Verdict:** the operator journey works end-to-end today —
submit, queue, steer, interrupt, clarify, chat with
citations, browse/edit files, QEMU compile+run with
approval-gated network and host installs, crash-recover,
verify receipts — with the eight defects above fixed and
regression-tested. The rough edges left are performance
under contention (mutex convoy, submit latency, QEMU
boot cost), not correctness. Full suite green after the
fixes (**780 tests OK, skipped=1** — 738 baseline + 32
embedding/predictive + 10 E2E regression tests).
Screenshots 24–27. The real-3B mission (item 9) reruns
when its box window opens; everything else in the
journey is proven.

### 9. Rough-edge polish: convoy, submit, dispatch, strict fields (2026-12-14)

The four performance/robustness edges §8 left open, fixed at
the root with regression tests. Measurements use a scripted
harness (real bridge + store, 30 seeded receipts, a poller
looping telemetry+capabilities+status; 500-file copy tree and
this repo as the git checkout) — before numbers were taken on
the pre-fix tree in the same session.

**Bridge mutex convoy** (`f91e5f3`). `verify()` now snapshots
job existence + ledger target under the mutex and computes
outside it; `telemetry()` snapshots bridge-owned state under
the mutex and computes outside; GPU/memory/inference/isolation
probes sit behind short-TTL single-flight caches (5–30 s);
embedding/predictive telemetry share one event fetch instead
of scanning 2000 events each per poll; `capabilities()` runs
`detect_all` behind a 30 s TTL cache keyed by (workspace,
path_dirs), invalidated on bridge-side installs (workspace
installs also change the key; the installs list itself stays
fresh). Root cause under the convoy: `receipts.verify_all`
re-verified and re-loaded the whole regula chain **per
receipt** — it now verifies + loads once per batch (failure
details and check order unchanged, tamper tests green).

| Measure | Before | After |
|---|---|---|
| verify under UI polling | 81.0 s | 6.4 s |
| poll cycle (telemetry+capabilities+status) | 81.7 s (blocked) | 0.06 s mean, 0.22 s max |
| status() while verify in flight | 86.5 s | 0.02 s |
| verify, quiet (30 receipts) | 45.2 s | 4.6 s |
| telemetry / capabilities, first call | 1.19 s / 2.91 s | 1.10 s / 1.63 s (cached after) |

**Submit blocks on workspace prep** (`f5b9f15`).
`Runtime.create_job(defer_prep=True)`: the synchronous contract
holds (job created, criteria normalized, budgets resolved,
clarification assessed and asked), but workspace prep + code
index + pre-steps + planning move to `_prepare_and_plan`,
which the worker runs before executing; the bridge submits
deferred (with fallback for runtimes without the parameter).
Answers/skip on a prep-pending job queue without finalizing;
the worker plans with the amended objective. Prep is
crash-idempotent (existing git worktree reused, index rebuilt,
planning skipped when tasks exist; a prep failure leaves
`prep_pending` set and the job interrupted, so resume retries
prep instead of executing unprepped; `prep_seconds` lands in
the pre-steps event). Measured: `bridge.start` on a git
checkout 7.01 s → 0.01 s; deferred `create_job` on a 500-file
copy tree 1.00 s (cold isolation probe), worker prep 0.46 s.
Trade-off, stated: deferred clarification questions are worded
without code excerpts (workspace not prepped yet).

**Opportunistic dispatch** (`8313ac2`). The Hub enables a 2 s
dispatch tick (`dispatch_tick_s`, off by default for tests and
direct construction). The tick acquires the bridge mutex
before dispatching — the same serialization API-triggered
dispatch uses — and `_launch` refuses jobs with a live worker,
so dispatch is single-flight with no double-launch race; the
scheduler loop's launches take the mutex too (they previously
launched unlocked). Regression test: a queued job launches
after the slot frees with no bridge call in between, and
further ticks do not double-launch.

**API silently ignores unknown create fields** (`f98cda8`).
`POST /api/engineering/jobs` rejects any field outside the
console's own allowlist (goal/profile/acceptance_criteria/
project/budget_preset/budgets/clarify) with a 400 naming the
field; unknown `budgets` keys are rejected the same way.
Agent-supplied endpoint/key fields are now rejected rather
than ignored (never honored either way; the old test was
updated to the stricter contract).

**Suite:** **791 tests OK (skipped=1)** chunked per file
(780 baseline + 11 new regression tests; the 11 custom-harness
files that report "Ran 0" under unittest discovery are
unchanged from the baseline's counting basis; QEMU file
25 OK included).

**Remaining rough edges (honest list):**

- `verify` still pays one redundant full-chain verification:
  `verify_all` verifies the ledger, then `bridge.verify`
  calls `regula.verify` again for height. Returning height
  from the snapshot would halve the remaining ~4.6 s.
- First telemetry/capabilities call after boot still pays the
  cold probes (~1–1.6 s); only polls are cached-fast.
- Deferred submit still pays the cold isolation probe
  (~1 s) inside config construction; cached thereafter.
- Capability detection after a **worker-side** install
  surfaces within the 30 s TTL, not instantly (bridge-side
  installs invalidate immediately).
- Jobs-list payload slimming (§8 suggestion) not done;
  `list_jobs` still builds full summaries per poll.
- QEMU guest boot cost + zombie reaping (§8) and the refusal
  "No citations" warning (§8) were out of this pass's scope
  and remain open.

### 10. Last named rough edges closed (2026-12-14)

The four edges §8–§9 left named, fixed with regression tests
and same-session before/after measurements (scripted harness:
real bridge + store, 30 seeded receipts, 31 seeded jobs;
QEMU numbers on the TCG guest under LoRA-track contention).

**Redundant chain verification** (`328630a`).
`_ledger_snapshot` returns height; `verify_all` carries the
ledger verdict (ok/height/error) in its result; `bridge.verify`
reuses it instead of calling `regula.verify` a second time
(the standalone call remains for paths with no snapshot).
Failure details and check order unchanged; tamper tests
green, including a new snapshot-tamper test.

| Measure | Before | After |
|---|---|---|
| chain verifications per `bridge.verify` | 2 | 1 |
| verify, 30 receipts, height 31 | 2.8–3.6 s | 2.3–2.7 s |
| verify, 30 receipts, height 201 | ~24.6–28.2 s (sum of both passes) | 13.4–16.6 s |

On a short chain the per-receipt store writes are the larger
share; on a realistic ledger the second chain pass was half
the cost and is now gone.

**Jobs-list payload slimming** (`8383423`). `list_jobs` ships
only the seven fields the queue rows render (id, status,
worker_active, queue_group, queue_position, goal,
launch_error); sorting still uses the full summary
internally, and model/provider/calls/usage/timestamps stay
on the per-job status endpoint. UI rendering identical.
Payload on 31 seeded jobs: **15,729 B → 10,720 B (−32%)**,
507 → 346 B/job; the 200-char goal is most of what remains.

**QEMU reaping + boot-path cost** (`cc5fa3b`). `_kill` now
waits in a bounded loop (re-issuing the group kill) until
the child is reaped; a child that still cannot be reaped is
tracked and swept on later start/stop instead of dropped as
a zombie. The executor stops a dead guest before replacing
it (control dir, log handle, child). Guests get
`PR_SET_PDEATHSIG` on Linux, so a SIGKILLed worker no
longer orphans a running guest holding the workspace share
(the §8 "zombies after kills"). Boot-path: `probe_qemu`
re-hashed the ~200 MB guest image and re-ran accel
detection on **every** tool call (0.59–0.91 s);
`guest_status`/`detect_accel` are now cached under stat
signatures (manifest hash in the key), so an unchanged
image costs a stat + a 17 KB hash (~0.000 s measured) and
any change re-verifies in full — tamper-after-cache is
tested. Guest boot itself is TCG/load-bound (53 s quiet,
77–114 s under contention; `-nodefaults` measured, no
attributable gain, not adopted). Escape suite **22/22**.

**Refusal "No citations" warning** (`04c0ccf`).
`conversation.chat` flags the instructed refusal
(`REFUSAL_TEXT`) in its result and the `chat_answer` event;
history passes the flag + `invalid_citations` through. The
console suppresses the warning for a refusal with no
dropped citations and keeps it for real uncited answers —
including answers whose invented citations were dropped.
Legacy transcripts match on the refusal text itself.
DOM-verified in Chromium: refusal clean, dropped-citation
answer warns, cited answer chips render.

**Suite:** **803 tests OK (skipped=1)** chunked per file
(791 baseline + 12 new regression tests; custom-harness
"Ran 0" files unchanged from the baseline's counting
basis; QEMU file 30 OK including integration).

**Verdict:** the named rough edges from §8–§9 are closed.
Accepted trade-offs that remain, stated plainly: guest boot
latency under TCG is inherent (warm-guest reuse already
amortizes it; WHPX/KVM hosts boot in seconds); the probe
cache trusts stat signatures between full verifications
(the manifest hash is in the key, and the threat model is
corruption/build drift, not a filesystem-write attacker who
could equally replace the QEMU binary); verify still pays
one full chain pass plus per-receipt store writes, which is
the honest cost of checking every signature.

### 11. Assisted mode: Python around the local model (2026-12-15)

Jero's direction: "Can we build it in a way so all pass even
if we wire in some python scripts to assist the local model?"
The bare-model numbers stand as the honest skill metric
(base 1/20, LoRA run 2 2/20 on held-out test20; wrapper root
cause: untrained `<tool_call>` marker embeddings). Assisted
mode targets the other number: **system-level verified
completion** — the console runtime wrapping the model so
format errors cannot sink a task. The two numbers are
reported side by side and never conflated. No mechanism is
keyed to any test task; all are general.

**Design rule:** Python handles format, routing, validation,
bookkeeping; the model handles judgment (what edit to make,
what code to write, which file to pick). Flag-controlled
(`assisted_mode` job config / `CETI_ASSISTED_MODE` env),
default OFF until measured; flag-off behavior is unchanged
(pinned by test).

**Mechanisms** (`hub/engineering/assisted.py`, wiring in
`runtime.py`/`router.py`):

1. **Grammar-constrained turns.** Local llama.cpp profiles
   get a JSON-schema `response_format` envelope —
   `{"calls":[{tool,arguments}×1–4]}` XOR `{"finish":...}` —
   built from the presented tool schemas (per-tool variants,
   `additionalProperties: false`). Malformed tool syntax is
   impossible; only choice errors remain. A provider 400/422
   retries once unconstrained (`grammar_fallback` journaled);
   external profiles keep native tool calls. Verified live
   against `llama-serve-safe` (Qwen2.5-Coder-3B): envelope
   compliance at 3-tool and 30-tool schemas; decode cost
   ≈ plain decode under equal contention (prompt eval
   dominates: ~6 tok/s on this 1.5-CPU box). The probe model
   twice chose `finish` with a hallucinated value — a choice
   error grammar cannot fix, which is what mechanisms 3–4
   and the claim check exist for.
2. **Repair layer.** Envelope parse → lenient extraction
   (balanced-JSON scan; marker-less/fenced/function shapes;
   unambiguous arg-shape inference) → schema validation →
   arg repair (harness-marker stripping inside argument
   strings, name mapping, type coercion, fills only when
   unambiguous from task context; judgment fields never
   invented) → error-specific re-prompt (exact validation
   error + schema), max 2 repairs per step, then standard
   failure accounting. Narrated intent ("I will now read…")
   re-prompts for the call itself. Every repair, extraction,
   and re-prompt is journaled (`assisted_repair`). Marker
   stripping was added 2026-12-16 after the patched-LoRA
   rescore showed a search pattern carrying a leaked
   `<tool_call>` marker inside a schema-valid string
   (grammar fixes structure, not string bodies; the strip
   runs before validation and touches only exact harness
   markers, never legitimate angle-bracket content).
3. **Criteria-met early exit + claim check.** After each
   tool group: cheap criteria state → authoritative
   `verify_criteria`. Verified non-text criteria
   force-finish; text criteria get a bounded finish
   directive (the answer is never composed from criterion
   needles). The claim check requires stated values to be
   grounded in finished tool results (numeric-aware) and
   writes `assisted:tool_evidence` rows; ungrounded or
   unstated values get specific feedback, not a generic
   failure. This kills the wander-after-correct-first-call
   failure class.
4. **Progress guard.** Workspace content signature +
   result-hash novelty; two sterile groups → stagnation
   directive + reasoner escalation; four → pause.
5. **Deterministic first-step router.** Conservative
   mechanical classification (arithmetic, named-file read +
   CSV aggregate, search-then-read, git inspection, run
   tests, diagnostics, list skills/files, count lines,
   supplied diff, URL fetch, capability detection, run
   named script) executed through the tool group, labelled
   `assisted-deterministic` in events/receipts (0 model
   tokens). Read-miss recovery lists the parent directory
   once; choosing the right file stays with the model.
   Also fixed: `delegate()` now propagates the assist flags
   and repoints the child at the parent workspace (child
   jobs previously ran in empty workspaces).

**Tests:** 38 (`tests/test_engineering_assisted.py`):
grammar schema/envelope, Router grammar + 400 fallback +
external exclusion, every repair class (incl. marker
stripping unit + runtime cases), early exit without
wandering calls, finish directive + claim grounding, router
mechanical-vs-judgment, progress guard, delegate workspace
sharing, flag-off identity. **Full suite: 847 tests, exit 0**
(2026-12-16; a repeat run was OOM-killed under LoRA-server
contention — the assisted file alone re-verified 38 OK).

**Measurement:** `benchmarks/tool-usage/run_assisted_test20.py`
— system pass = job `verified_complete` AND the test20
scorer's final+answer checks; criteria mapping is the
operator expressing each task's own checks; per-mechanism
attribution from `assisted_*` events ("saved by X" =
passed ON, failed OFF, X fired). LoRA-track box priority:
cmdline-scanned gate + obtainable-RAM gate, server yields
while the window is closed, per-task checkpoint/resume,
transport-invalid attempts rerun (never counted as
failures).

| Metric | Bare model (skill) | System, assist OFF | System, assist ON |
|---|---|---|---|
| test20, base 3B | 1/20 | _pending_ | _pending_ |
| test20, patched base (control) | 0 passed / 18 validly scored / 20 attempted (T15+T19 invalid runner_error rows) | — | — |
| test20, patched base+LoRA | **9/20** (9 passed / 20 scored; tool-only 13/20 at 1.0, mean 0.684; 0 malformed; parse fails 0/20) | **0/20** system completions (7 rows externally correct but unverified) | **13/20** system completions |

**Rescore failure classes → mechanisms.** The patched-LoRA
bare rescore (9/20, up from 2/20 unpatched) eliminated the
wrapper class; what remains is exactly what assisted mode
targets: premature_finish ×3 (claim check + verification
feedback continuation), loop ×3 (criteria-met early exit +
progress guard), wrong_args ×2 (grammar + marker strip +
error re-prompt), final_state_fail + answer_fail
(verification feedback + claim grounding). One runner_error
(infra) is excluded from mechanism claims.

**Final measurement (2026-12-19/20).** Patched base+LoRA,
system-level verified completion: **assist OFF 0/20,
assist ON 13/20** (bare skill baseline unchanged: 9/20
full, 13/19 tool-only). OFF is stricter than the bare
harness — the runtime requires independent verification,
and 7 OFF rows (T04, T12, T13, T14, T15, T18, T19) stated
externally-correct answers but failed verification or
finish discipline. ON passes: T01, T02, T03, T04, T07,
T09, T12, T13, T15, T17, T18, T19, T20. Per-mechanism
saves (passed ON, failed OFF, mechanism fired): router
12, early exit 13, grammar 12, repair 5 (marker-strip
decisive on T02), claim check 5, evidence finish 2 (T02,
T20 — evidence-composed answers, disclosed separately
from model-finished passes). Iteration added, each from
a measured failure class: directed finish/tool turns,
degenerate-turn grammar relaxation (latched), transport
backoff, evidence finish at any budget exhaustion,
capability degradation, self-contained git workspaces,
progress-guard criterion hints, syntax feedback on
Python writes, edit-ambiguity suggestions, call-group
truncation, verification feedback naming the failing
command, approval-gated tools as feedback, verification
outcomes as evidence, network category grant, evidence
windows for long results. Harness budgets were widened
mid-measurement (max_calls 12→24, max_seconds
5400→14400; disclosed in result files; earlier rows keep
original budgets).

**Honest ceiling: 13/20.** The 7 remaining failures
(T05, T06, T08, T10, T11, T14, T16) reproduce across two
independent full-code runs in three judgment/generation
classes no general harness mechanism closes:
state-changing action refusal (guard hints name the
unmet file criterion; the model never writes/edits),
feedback-application failure (the exact unique edit /
failing argv is named; the model repeats the failing
action), and generation corruption (marker-stripped
content remains semantically garbage). Every
format/routing/validation/bookkeeping class is closed.
Full evidence:
`benchmarks/tool-usage/results/CEILING_EVIDENCE_i11clean.md`.
Raising the ceiling needs a stronger worker (run-3
retrain with trainable embeddings, or the 3060 7B path).

### 12. Embedding-assist measurement + predictive calibration (2026-12-16/18)

The §6/§7 flags got their measurement. **Predictive calibration**
(`benchmarks/tool-usage/results/predictive-calibration.md`): 61 terminal
outcomes (47 base-3B, 12 unknown-model, 2 Gemma; 12 task groups),
leave-one-out and leave-one-task-out against the shipped estimator
(K=12, MIN_SIM 0.20, MIN_NEIGHBORS 6, MIN_MODEL_EVIDENCE 3).
Leave-one-task-out: coverage 51/61, hit rate 0.843, Brier 0.089;
confident route-away (p<0.4) was 10/10 actual failures; the top bucket
[0.75–1] succeeded 0.909 (n=33) while mid buckets were small-n and
miscalibrated downward. Strong route-away signal, weak precise
probability; meaningful calibration needs ≥30 outcomes/model across
≥15 task shapes.

**Assist A/B** (base Qwen2.5-Coder-3B, 12-task suite, seed-bank
Jaccard 0.167; full table in
`benchmarks/tool-usage/results/assist-ab-verdict.md`): OFF **2/12**,
ON **0/10 valid** (t01/t04 transport-invalid-exhausted, recorded
unpaired). On paired valid rows ON lost both OFF passes (t06, t11)
and gained none. Assist was verifiably active (3 examples/task,
10–12 of 31 tools presented, key tools present in the presented sets,
zero gated-out attempts); the failure mode was inaction — the base 3B
mostly stopped after one call with no tool use. ON's lower
failed-call rate (0.20 vs 0.466), zero off-path rate, and −89%
tokens-in are denominator artifacts of doing less, not evidence of
better tool use. Wall times include gate waits/restarts across 11
reboots and are not latency-comparable.

**Defaults: both flags stay OFF.** `embedding_assist` flips only after
a re-measure with a stronger WORKER or a presentation retune shows a
completion gain. `predictive_routing` flips only after the
predictive-vs-reactive A/B (fixture staged; no box window opened
after the assisted-mode measurement — sys_measure held priority
throughout) shows saved budget without lost completions. Screenshots:
`22-assist-telemetry.png` (assist surfacing: 12/31 tools presented,
examples/code chunks retrieved, calibration line) and
`23-backup-proposal.png` (backup-pick proposal card). (Two files
numbered 22 exist — a parallel-worker collision, left as is.)
Measurement-infra fix along the way: server restarts now retry
through the window gate (fb55fd1) after a 320 s model load beat the
suite runner's 300 s ready deadline and killed a run mid-ON;
conditions, budgets, and scoring unchanged.

## Standing rules

- No commit, push, merge, or deploy from a work package without the
  operator's explicit word.
- Physical disk/firmware writes stay disabled in Phase A (see
  [../SECURITY.md](../SECURITY.md)).
- Progress entries record **actual results**, with evidence — not
  intentions dressed as outcomes.
