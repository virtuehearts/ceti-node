# CETI autonomy — Phase A architecture

Status: **Phase A, branch-only** (`feat/ceti-code-console`). This document
describes the design being built on that branch. It is not merged, not
released, and not a claim that every component below is finished. Where a
capability is planned rather than implemented, this document says so.

CETI's autonomous runtime is CETI's own. Phase A does **not** depend on
Hermes, OpenClaw, or any other external agent harness, in production code
or at runtime. Those systems appear only as pinned comparison baselines in
[AUTONOMY-BENCHMARK.md](AUTONOMY-BENCHMARK.md).

> CETI-node — from sovereign AI terminal to sovereign autonomous workstation.

## Key design principle: context efficiency

**Spend inference tokens on reasoning, not on operations that ordinary
software can already perform.**

Mechanisms that implement this principle:

- **Code indexing + targeted retrieval.** The runtime indexes the
  workspace (symbols, files, tests) with ordinary software, then retrieves
  only the windows a task needs. The model is not fed whole repositories.
- **Vector memory.** Prior verified findings, procedural notes, and task
  context are retrieved by relevance, not replayed wholesale.
- **Deterministic tools.** Grep, parsing, test runs, checksums, builds,
  and audits are performed by deterministic code. Their structured results
  — not raw dumps — are what the model reasons over.
- **Structured compaction.** Long sessions are compacted into typed
  summaries (decisions, open questions, evidence pointers, file hashes),
  not free-form paraphrase that can silently drop a constraint.

Headline efficiency metrics (measured in the benchmark, never asserted):

- tokens per **verified** completion (all trials in the denominator),
- retrieved bytes vs. total repo bytes per task,
- compaction count per task,
- model calls avoided by deterministic steps (steps completed by tools
  with no model call, counted explicitly).

## Source layout

Phase A adds or extends these modules. Ownership is split across workers;
this document describes the intended shape, not who wrote which line.

```
hub/
  autonomy.py                  CLI entry point and job control surface
  engineering/
    runtime.py                 execution cycle, scheduling, heartbeat
    planner.py                 mission -> task graph decomposition
    worker.py                  task execution loop (model + tools)
    router.py                  provider routing (local-first)
    context.py                 indexing, retrieval, compaction
    store.py                   SQLite persistence (jobs, tasks, events)
    policy.py                  permissions, approvals, budgets
    executor.py                tool execution boundary
    verifier.py                independent acceptance checks
    receipts.py                REGULA_CORE signed receipts
    tools/
      shell.py                 bounded subprocess tool
      filesystem.py            workspace file tools
      browser.py               browser/fetch tool (policy-gated)
      adb.py                   read-only-by-default ADB tool
      ssh.py                   SSH tool (policy-gated)
      git.py                   git tool (no push without approval)
      build.py                 build/test runner tool
  console_bridge.py            bridge between Hub UI and the runtime
  codeagent.py                 existing code agent (extended, not replaced)
  cloud.py                     existing provider plumbing (extended)
  memory.py                    existing vector memory (extended)
  regula.py                    existing REGULA_CORE ledger (extended)
  web_ui.html                  existing Hub UI (extended with the console)
```

Runtime data lives outside the source tree:

```
data/autonomy/
  jobs.db                      SQLite durable state
  workspaces/                  per-job isolated workspaces
  checkpoints/                 resumable checkpoints
  receipts/                    signed receipt records
```

## Personality and project files

The loader reads operator-authored files at the workspace root. These are
**operator instructions to the runtime**, and are treated differently from
untrusted content (see [SECURITY.md](SECURITY.md)):

- `AGENTS.md`, `SECURITY.md`, `SOUL.md` — primary personality/project files.
- Also supported by the loader: `AGENT.md`, `TOOLS.md`, `MEMORY.md`,
  `SKILLS.md`, `TASKS.md`.

Rules:

- Personality lives in these local files, never loaded from a provider.
- A file inside a target repository being worked on is **untrusted data**,
  not an operator instruction, even if it is named `AGENTS.md`. The loader
  distinguishes the operator's root files from task-workspace content.
- Changes to personality files are operator actions; the runtime does not
  rewrite them without approval.

## Architecture overview

```
Operator (CETI code console / CLI)
        |
        v
  console_bridge  ---- approvals ---->  policy
        |                                  ^
        v                                  |
     runtime  ->  planner -> task graph -> worker
        |                                  |   ^
        v                                  v   |
      store (SQLite)                  executor -> tools (shell/fs/browser/
        |                                  |        adb/ssh/git/build)
        v                                  v
   checkpoints                      verifier (independent checks)
        |                                  |
        +------------ receipts (REGULA_CORE signed) ------------+
                                   |
                              router -> providers (local-first)
                                   |
                              context (index/retrieval/memory/compaction)
```

- **runtime** owns the execution cycle and the heartbeat.
- **planner** turns a mission into a task graph with explicit acceptance
  criteria per task.
- **worker** runs one task: retrieve context, call the model (via router),
  execute proposed tool calls (via executor, gated by policy), repeat
  within budget.
- **executor** is the only path from a model proposal to a real action.
  The model proposes; trusted code disposes.
- **verifier** runs independent acceptance checks. A model's claim that a
  task is done is never, by itself, verification.
- **store** persists every state transition so work survives restarts.
- **receipts** signs records of completed, verified steps into the
  REGULA_CORE ledger chain.
- **router** picks providers local-first under operator data policy.
- **context** keeps token spend on reasoning (see principle above).
- **policy** decides what needs approval, what is denied outright, and
  what budgets apply.

## Execution cycle

One task runs this cycle until it verifies, fails, exhausts its budget, or
is stopped by the operator:

1. **Claim.** Worker claims a ready task from the store (atomic state
   transition; see below).
2. **Retrieve.** Context assembles a bounded packet: task statement,
   acceptance criteria, indexed code windows, relevant memory, prior
   verified findings, and the compacted session state.
3. **Propose.** The model returns either tool calls or a completion claim.
4. **Gate.** Policy classifies each proposed tool call: allow, require
   approval, or deny. Denied calls return a structured refusal to the
   model; they never execute.
5. **Execute.** Approved/allowed calls run through the executor with
   timeouts, output caps, and a scrubbed environment. Results are stored
   as evidence, then summarized for the model.
6. **Checkpoint.** After each step, the store records progress so a crash
   or restart resumes from the last durable state, not from zero.
7. **Verify.** On a completion claim, the verifier runs the task's
   independent acceptance checks (tests, artifact checks, negative
   tests). Only a pass marks the task verified.
8. **Receipt.** A verified completion writes a signed REGULA receipt
   (below). A failed verification returns the task to the worker with the
   failure evidence, within budget.

Non-idempotent actions are never blindly replayed on resume: the store
records intent before execution and outcome after, and resume reconciles
the two (see Recovery).

## SQLite schema summary

`data/autonomy/jobs.db` is the durable source of truth. Summary of the
Phase A schema (exact DDL lives in `hub/engineering/store.py`):

| Table | Purpose | Key fields |
|---|---|---|
| `jobs` | One mission | `id`, `title`, `goal`, `state`, `provider_profile`, `budgets_json`, `created_at`, `updated_at` |
| `tasks` | One node of a job's task graph | `id`, `job_id`, `parent_id`, `title`, `acceptance_json`, `state`, `attempts`, `claimed_by`, `heartbeat_at` |
| `steps` | One worker cycle step | `id`, `task_id`, `seq`, `kind`, `tool`, `args_hash`, `state`, `started_at`, `finished_at` |
| `events` | Append-only audit log | `id`, `job_id`, `task_id`, `kind`, `payload_json`, `created_at` |
| `approvals` | Approval requests/decisions | `id`, `task_id`, `action_hash`, `state`, `requested_at`, `expires_at`, `decided_at`, `decided_by` |
| `evidence` | Tool outputs and check results | `id`, `task_id`, `step_id`, `kind`, `sha256`, `path`, `summary` |
| `receipts` | Signed completion records | `id`, `task_id`, `receipt_hash`, `prev_hash`, `signature`, `created_at` |
| `usage` | Provider usage accounting | `id`, `job_id`, `provider`, `model`, `prompt_tokens`, `completion_tokens`, `cost`, `recorded_at` |
| `memory_notes` | Procedural memory entries | `id`, `scope`, `kind`, `body`, `evidence_ref`, `verified`, `created_at` |

Design rules:

- Every state transition is a single SQLite transaction.
- `events` is append-only; corrections are new events, not edits.
- Large payloads (logs, artifacts) live as files under the job workspace;
  the database stores their hashes and paths.
- Budgets are persisted and never reset by a resume.

## Job and task states

Job states:

```
queued -> running -> waiting_approval -> running -> verifying
  -> completed | failed | stopped | budget_exhausted
```

Task states:

```
pending -> ready -> claimed -> running -> verifying -> verified
                     |          |             |
                     |          +-> blocked (approval / dependency)
                     +-> failed -> ready (retry, within attempt budget)
```

- `verified` is reachable only through the verifier, never by model claim.
- `blocked` records *why* (approval pending, dependency unmet, provider
  outage) so the console can show a reason, not just a stall.
- Terminal states (`completed`, `failed`, `stopped`, `budget_exhausted`)
  are final for that job; continuing work means a new job or an explicit
  operator resume that records a new event.

## Provider profiles and privacy

Routing is **local-first**. A provider profile is an operator-chosen,
named configuration:

| Profile | Meaning | Data that may leave the machine |
|---|---|---|
| `local-only` | Local model on operator hardware (e.g. RTX 3060) | None |
| `local-first` | Local by default; cloud only for named step kinds, with approval | Only the step packet for approved cloud steps |
| `cloud-assisted` | Cloud allowed within budget and data policy | Task packets per policy; secrets and device identifiers still excluded unless explicitly allowed |

Rules:

- The default profile is local. Cloud use (e.g. OpenRouter) requires the
  profile to allow it, budget headroom, and — for step kinds the policy
  marks sensitive — operator approval.
- Provider outage handling is bounded backoff and, where the profile
  allows, failover. Failover never resets budgets and never widens the
  data policy.
- Usage (tokens, cost where the provider reports it) is recorded per call
  in `usage`. Unknown usage is recorded as unknown, never as zero.
- API keys come from the operator's environment/secret storage. They are
  never written into jobs, prompts, receipts, or workspaces.

## Tool registry

Tools are registered in trusted code with a fixed manifest. The model can
only invoke registered tools, with schema-validated arguments.

| Tool | Phase A scope | Default policy |
|---|---|---|
| `filesystem` | Read/write inside the job workspace only | Read: allow. Write: allow in workspace; outside: deny |
| `shell` | Bounded subprocess, fixed argv templates where possible | Approval for anything beyond allowlisted read-only commands |
| `build` | Test/build runners in the workspace | Allow with timeouts and output caps |
| `git` | Status/diff/log read; commit on approval | Push/merge: approval; force operations: deny |
| `browser` | Fetch/read pages as data | Allow reads; form submission: approval |
| `adb` | Read-only device audit (fixed argv) | Allow audit reads; any device write: deny in Phase A |
| `ssh` | Remote commands on operator-named hosts | Approval per host/session |

Every tool declares: name, argument schema, side-effect class
(read / workspace-write / external / privileged), timeout, output cap,
and whether its output is untrusted data (browser, logs, repo content:
always untrusted).

## Permission and approval model

- **Deny by default.** Anything not classified as allowed needs approval
  or is denied.
- **Approvals bind to an action hash.** An approval covers exactly one
  canonicalized action (tool + arguments + target). Changing any argument
  invalidates it. Approvals expire, are single-use, and cannot be
  replayed; a replayed or mismatched approval is denied and logged.
- **Side-effect classes.** Read-only and workspace-local actions can be
  pre-allowed by profile. External, privileged, destructive, and
  physical-device actions always need a fresh approval in Phase A — and
  physical disk/firmware writes are disabled outright (see SECURITY.md).
- **Budgets.** Per-job caps on model calls, tokens, wall time, and (where
  known) cost. Hitting a cap stops the job in `budget_exhausted`; it does
  not silently continue.
- **Operator stop.** The operator can stop a job at any time; in-flight
  tool calls are cancelled where the executor can do so safely, and the
  stop is recorded as an event.

## Sandbox limitations (honest scope)

Phase A is a trusted-single-operator system, not a hostile-multiuser
sandbox. Specifically:

- Workspace path checks, symlink checks, and argv discipline are
  **containment aids, not OS-enforced isolation**. A subprocess tool runs
  with the operator's OS privileges unless the deployment adds real
  isolation (container/VM/restricted user), which Phase A plans for
  builds but does not universally enforce.
- The model is untrusted; tool *outputs* (web pages, logs, repo files)
  are untrusted. Trusted code — policy, executor, verifier, store — is
  the security boundary. See [SECURITY.md](SECURITY.md) for the full
  threat model and what is **not** a sandbox.

## REGULA receipts: claims, evidence, verified

Three different things are kept distinct everywhere in Phase A:

- **Claim** — what the model or a tool *says* happened. Untrusted until
  checked.
- **Evidence** — artifacts produced by execution: test output, file
  hashes, command transcripts, screenshots. Stored with hashes in
  `evidence`.
- **Verified** — the verifier independently checked the evidence against
  the task's acceptance criteria and it passed.

A **REGULA receipt** is written only for a verified completion. Receipt
format (canonical JSON, signed with the node's secp256k1 identity key over
double-SHA256, chained by `prev_hash`, consistent with `hub/regula.py`):

```json
{
  "kind": "autonomy_receipt",
  "version": 1,
  "job_id": "...",
  "task_id": "...",
  "title": "...",
  "acceptance": ["criterion ids that were checked"],
  "evidence": [{"kind": "test_run", "sha256": "...", "path": "..."}],
  "artifacts": [{"path": "...", "sha256": "..."}],
  "provider": {"profile": "local-only", "model": "..."},
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost": null},
  "prev_hash": "...",
  "created_at": "RFC3339 UTC",
  "signature": "DER hex"
}
```

- The receipt hash is the double-SHA256 of the canonical receipt
  including its signature, matching the existing ledger convention.
- Tampering with a receipt, its evidence, or the chain must be detectable
  by re-verification; the benchmark tests this explicitly.
- A task that is merely *reported* complete by the model has a claim and
  maybe evidence, but **no receipt** and state is not `verified`.
- Receipts record what was verified, not what was intended. Failed and
  unverified work is visible in `events`, not hidden.

## CLI and API usage

CLI (via `hub/autonomy.py`; exact flags are defined by `--help` on the
branch):

```sh
python -m hub.autonomy start "<mission>" --profile local-only
python -m hub.autonomy status <job_id>
python -m hub.autonomy resume <job_id>
python -m hub.autonomy stop <job_id>
python -m hub.autonomy approvals <job_id>
python -m hub.autonomy approve <approval_id>
python -m hub.autonomy deny <approval_id>
python -m hub.autonomy receipts <job_id>
```

The console bridge (`hub/console_bridge.py`) exposes the same operations
to the Hub UI as structured calls: start/stop/resume a job, list tasks
and steps, fetch evidence, decide approvals, and stream telemetry. The
bridge performs no privileged action itself; it forwards to the runtime,
where policy applies identically to CLI and UI requests.

Hub HTTP routes implemented in Phase A:

```text
GET  /api/engineering/profiles
GET  /api/engineering/jobs
POST /api/engineering/jobs
GET  /api/engineering/jobs/<id>
GET  /api/engineering/jobs/<id>/events?after=N
POST /api/engineering/jobs/<id>/resume|pause|cancel|steer
GET  /api/engineering/approvals?job=<id>
POST /api/engineering/approvals/<id>/decision
GET  /api/engineering/jobs/<id>/artifacts
GET  /api/engineering/jobs/<id>/artifacts/<artifact_id>
GET  /api/engineering/jobs/<id>/file?path=<workspace-relative-path>
POST /api/engineering/jobs/<id>/file
GET  /api/engineering/jobs/<id>/verify
GET  /api/engineering/telemetry?job=<id>
```

Acceptance criteria may be structured objects or operator strings. The
string forms are normalized before planning and verification:

- `file:path` — the workspace file exists.
- `contains:path:text` — the workspace file contains `text`.
- `notcontains:path:text` — the workspace file does not contain `text`.
- `command:argv...` — the bounded command exits zero.
- `artifact:path` — a registered/workspace artifact exists.
- `receipt` — REGULA receipt verification succeeds.
- Any other text is a text criterion and still requires independent
  evidence; model prose alone does not satisfy it.

The editor file route is an operator action, separate from AI-controlled
execution and from the manual SSH terminal. Reads and saves are confined
to the job workspace, symlinks are refused, saves are capped at 256 KiB,
and each save records a checkpoint, an `operator_edit` event, and an
artifact entry with the new SHA-256.

## CETI code console (UI)

The console is the primary Phase A interface, extending `web_ui.html`.
Documented layout:

- **Header telemetry strip:** `CETI-NODE // AUTONOMOUS CODE CONSOLE`,
  `MYA-04`, GPU, `ENGINE LOCAL/API`, `CONTEXT used/limit`,
  `REGULA VERIFIED`, `MEMORY PERSISTENT`, `HEARTBEAT ACTIVE`.
  **Header values are measured or shown as unknown — never decorative.**
  If GPU telemetry cannot be read, the strip says so; it does not display
  a plausible-looking number.
- **Workspace tree:** the job workspace, with files changed by the job
  marked.
- **MYA ENGINEERING SESSION:** mission input —
  "Enter mission or terminal instruction..." — with the running task
  graph, step log, and evidence inline.
- **Tabs:** `TERMINAL` / `ARTIFACTS` / `TELEMETRY` / `APPROVALS`.
  Approvals show the exact canonical action being approved, its hash,
  and its expiry — the operator approves an action, not a vibe.

## Recovery and heartbeat

- The runtime writes a heartbeat (`tasks.heartbeat_at`, job-level
  liveness) while working. A stale heartbeat marks a task reclaimable.
- On restart, the runtime reconciles: tasks in `running` with stale
  heartbeats return to `ready`; steps recorded as *intended* but not
  *completed* are reconciled against evidence before any re-execution,
  so non-idempotent actions are not duplicated.
- Checkpoints under `data/autonomy/checkpoints/` plus the SQLite state
  are sufficient to resume; no in-memory-only state is load-bearing.
- Budgets, approvals, and usage survive restarts unchanged. A crash may
  consume a reserved model request; that consumption is recorded as
  unknown-usage rather than silently refunded.
- Safe crash recovery is a benchmarked property (kill/restart during
  safe work), with a proposed target of 95%+ safe recovery once the suite
  has adequate repetitions. It is a target, not a measured result.

## Procedural memory

- `memory_notes` stores *procedures that worked*: a verified sequence,
  its preconditions, and a pointer to the evidence that verified it.
- Only verified outcomes become procedural memory. A model's unverified
  suggestion is stored, if at all, as an unverified note and is never
  presented to later tasks as established procedure.
- Procedural memory is retrieved through the same context-efficiency path
  as other memory: small, relevant, cited by evidence reference.
- Operator can inspect and delete memory notes; deletion is an event, not
  a silent rewrite of history.

## Known Phase A limitations vs. B/C/D

Phase A is deliberately narrow. Planned later phases (names are planning
labels, not commitments):

- **Phase A (this branch):** single-operator runtime, SQLite jobs,
  local-first routing, tool registry with approvals, verifier, REGULA
  receipts, code console, tablet mission groundwork. Builds run in the
  workspace; physical-device writes disabled.
- **Phase B (planned):** OS-enforced isolation for executors
  (container/VM/restricted-user backends), richer browser tooling,
  multi-worker scheduling.
- **Phase C (planned):** supervised physical-device workflows (e.g.
  approved SD-card imaging with verified recovery), broader provider
  routing, cost-cap enforcement in currency where providers report it.
- **Phase D (planned):** multi-node job sharing over the existing node
  network, with signed job/evidence exchange.

Known Phase A limitations, stated plainly:

- No OS-enforced sandbox for subprocess tools (see above).
- Single host, single operator; no concurrent multi-user safety.
- Cost caps are exact only where providers report usage/cost; otherwise
  token/call caps are the enforceable bound.
- Browser tooling reads pages as data; full interactive browser
  automation is later work.
- The tablet mission stops at a prepared, checksummed image artifact plus
  instructions. Writing it to a physical card or device requires the
  Phase C supervised workflow and explicit operator authorization.

## Capability phase: detect every step, install what's missing

The console tab is labelled **code** and sits right of Chat;
the Hub opens on Chat and remembers the last view selected.
The harness detects every setup
step a mission needs and installs missing dependencies itself:

- **Capability registry + detector** (`hub/engineering/capabilities.py`):
  adb, git, python, pip, node, make, gcc, arm cross-gcc, dtc, mkimage,
  qemu, nvidia-smi, playwright — each with a fixed-argv probe reporting
  present/missing + version deterministically, no model call.
- **Installer**: workspace scope downloads pinned, SHA-256-verified
  builds into the job tool directory (`workspaces/<job>/tools/`) and
  puts them first on the job PATH — autonomous, because it cannot
  touch the host. ADB (platform-tools 37.0.4) is the flagship. Host
  scope (apt/brew/winget, host pip) requires the operator's
  `allow_install` flag plus a consumed approval. Every install is a
  signed REGULA receipt (tool, version, source URL, SHA-256).
- **Planner prerequisite pass**: the task graph always includes host
  detection, capability ensure steps, tablet detection, and the
  read-only ADB audit when the mission needs them — even when the
  model plan omits them. Deterministic steps run without inference
  tokens and verify against their own criteria. Detection-only
  capabilities (nvidia-smi) are probed by host detection, never
  turned into ensure steps that cannot succeed.
- **Missing-binary recovery**: a tool that fails because its binary
  is missing triggers detection → install → one retry, journaled
  and receipted.
- **Parity surface**: `run_console` workspace shell streaming to the
  TERMINAL tab, `git_log`/`git_commit`, web search, Playwright
  browser installs, `memory_search`, workspace skills, and durable
  recurring schedules. The per-capability comparison against
  Hermes/OpenClaw (benchmarks only, never dependencies) is in
  [CAPABILITY-MATRIX.md](CAPABILITY-MATRIX.md).
- **Proof**: `scripts/demo_capability_mission.py` runs a mission
  with `adb` absent from the host PATH; the harness detects it,
  downloads platform-tools from Google (pinned SHA-256), lists
  devices, writes the report, and reaches `verified_complete` with
  the full receipt chain verified.

## First mission (end-state)

> "Mya, detect my attached Hipstreet tablet, research its hardware,
> compile a compatible Linux operating system, test everything possible
> and prepare a bootable image. Use my RTX 3060 and only use OpenRouter
> when necessary."

Phase A groundwork for that mission — read-only audit, research plan,
build plan, safety gates — lives in
[`engineering/tablet/`](../engineering/tablet/README.md). The mission
framing is fixed: local RTX 3060 first, OpenRouter only when necessary
and authorized, progress preserved across restarts, and **actual results,
not instructions** — the runtime does the work and reports evidence, it
does not hand the operator a to-do list dressed as a result.

See also: [SECURITY.md](SECURITY.md) ·
[AUTONOMY-BENCHMARK.md](AUTONOMY-BENCHMARK.md) ·
[engineering/PROGRESS.md](engineering/PROGRESS.md)
