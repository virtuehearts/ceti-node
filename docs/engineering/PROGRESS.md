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

## Standing rules

- No commit, push, merge, or deploy from a work package without the
  operator's explicit word.
- Physical disk/firmware writes stay disabled in Phase A (see
  [../SECURITY.md](../SECURITY.md)).
- Progress entries record **actual results**, with evidence — not
  intentions dressed as outcomes.
