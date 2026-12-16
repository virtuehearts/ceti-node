# CETI code — capability matrix vs Hermes / OpenClaw

Status: branch `feat/ceti-code-console`, Phase A + capability phase.
Hermes and OpenClaw are **benchmarks only** — CETI has no dependency on
either, in code or at runtime. This matrix records, per capability,
what those harnesses can do, where CETI stood after Phase A, and what
this phase built. "Have" means implemented and covered by tests in
this repo; "partial" names the remaining gap honestly.

| Capability | Hermes / OpenClaw | CETI after Phase A | This phase |
|---|---|---|---|
| File create / edit / patch / search | have | have (filesystem tools, snapshots) | — |
| Shell + console in workspace | have (shell tool) | partial: argv-first `run_command`, output in events | **have**: `run_console` workspace shell (pipes/redirects/globs), job tools on PATH, output streamed to the TERMINAL tab via `tool_output` events |
| Git status / diff | have | have | — |
| Git log / commit | have | missing | **have**: `git_log`, `git_commit` (confined paths, local only — push stays a publication action, approval-gated by policy, no push tool) |
| Code execution (Python) | have | have (`run_python`, venv-aware now) | venv python picked up automatically after workspace installs |
| Compiled builds / tests | have | have (`run_build`, `run_tests`) | job tool dirs on PATH so installed toolchains are what runs |
| Dependency detection | partial (model-driven) | missing | **have**: capability registry + deterministic detector (`detect_capabilities`): present/missing + version for adb, git, python, pip, node, make, gcc, arm cross-gcc, dtc, mkimage, qemu, nvidia-smi, playwright |
| Dependency installation (pip) | have | partial: host pip only, approval-gated | **have**: workspace scope installs into the job venv autonomously; host scope keeps the approval gate |
| Dependency installation (system tools) | have (shell + package manager, model-driven) | missing | **have**: pinned, SHA-256-verified workspace downloads (Android platform-tools 37.0.4, Node 22.24.0, Arm GNU Toolchain 14.2.rel1) + venv installs (Playwright); host installs via apt/brew/winget behind `allow_install` + consumed approval; every install a signed receipt |
| Step detection ("detect every step needed") | model-driven planning | model-driven planning | **have**: deterministic prerequisite pass — host/GPU detection, capability ensure steps, tablet detection, ADB audit, and the Hipstreet scaffold chain are guaranteed in the graph even when the model omits them; missing-binary recovery installs + retries mid-task |
| Web research | have (search + fetch) | partial: fetch only | **have**: keyless DuckDuckGo HTML search + fetch (untrusted-labelled output) |
| Browser automation (real JS) | have | partial: Playwright if present | **have**: `playwright` capability installs Playwright + Chromium into the job tool dir; automation uses the job browser; missing browser triggers install+retry |
| SSH | have | have (stored-host only, approval) | — |
| ADB / hardware diagnostics | partial (via shell) | partial: fixed-argv audit, fails if adb absent | **have**: ADB flagship — detect, download platform-tools, `adb devices`, read-only audit; deterministic detect/audit steps with honest no-device reports |
| Sub-agent delegation | have | have (`delegate_task`, depth/call bounds) | — |
| Long-term memory | have | have (vector memory, fail-soft) | **have**: `memory_search` tool over task memory + verified procedures + vector memory (honest "unavailable" when no embedding server) |
| Task memory / procedures | partial | have (SQLite task memory, procedures after verification) | procedures recorded only for verified model work, never for setup steps |
| Skills | have (SKILL.md libraries) | partial: guidance files only | **have**: workspace `skills/<name>/SKILL.md` loaded into guidance (capped/redacted) + `list_skills` tool; skills can never widen permissions |
| Scheduled / recurring work | have (cron) | missing (heartbeat only) | **have**: durable schedules (SQLite), scheduler tick creates due jobs, console + CLI management; missed intervals collapse to one run |
| Heartbeat / liveness | have | have (lease heartbeat, zero tokens) | — |
| Operator steering / approvals | have | have (steering at step boundaries, digest-bound one-use approvals) | host installs join the same approval flow |
| Context compression | have | have (tool-group-safe compaction + telemetry) | — |
| Sandboxing / permissions | have (varies) | have (policy in runtime code; bubblewrap when proven, else restricted subprocess, fail-closed privileged) | workspace installs autonomous-but-confined (job dir, pinned hashes); host installs: `allow_install` + approval + fixed argv |
| Signed receipts / audit trail | partial (logs) | have (REGULA_CORE receipts, tamper-evident) | installs, detections, and audits are receipted steps |
| Offline / local-first operation | partial | have (local llama.cpp first, disclosure policies, privacy gate) | capability downloads are the only new network use, and only for pinned public tool archives |
| Provider routing + cost tracking | have | have (local-first router, usage/cost ledger) | deterministic steps spend zero inference tokens and say so in metrics |

## Design notes

- **Detection is deterministic.** Probes are fixed argv from the
  registry (`adb version`, `git --version`, …), never model-chosen.
  The model can ask (`detect_capabilities`) but cannot invent a probe.
- **Installs are pinned.** Every workspace download names an exact
  version, URL, byte size, and SHA-256 verified before extraction;
  extraction rejects path traversal and absolute paths. A checksum
  mismatch installs nothing and records a failed install + receipt.
- **Two install scopes.** Workspace scope (job tool directory) is
  autonomous because it cannot touch the host. Host scope
  (apt/brew/winget, host pip) requires the operator's
  `allow_install` profile flag plus a consumed, digest-bound
  approval. An operator pressing "Host install" in the console (or
  running the CLI) is the enablement act for that one install; the
  approval card still gates execution.
- **Detection-only capabilities** (nvidia-smi) get no ensure step:
  `detect_host` probes and records them. An ensure step that can
  never succeed would fail every mission on hardware without it.
- **The prerequisite pass guarantees completeness.** The model still
  decomposes the mission work; the harness guarantees the setup
  chain. For the Hipstreet mission the graph is always: detect host
  → ensure ADB → ensure toolchain → detect tablet → read-only ADB
  audit → identify board/drivers → sunxi/U-Boot research → kernel/
  rootfs → Alpine image → verify.
- **Missing-binary recovery** closes the loop mid-task: a tool that
  fails because its binary is missing triggers detection, install,
  and one retry — journaled and receipted, capped per capability.

## Remaining gaps (honest)

- **Live-model smoke** on the operator's RTX 3060 / local llama.cpp
  has not run yet; sandbox verification uses scripted providers.
- **OS sandbox hardening** (Phase B): bubblewrap is used only when a
  live probe proves it; otherwise `restricted_subprocess` with
  fail-closed privileged actions. Windows has no bubblewrap path.
- **Playwright pin** is version-pinned (1.49.1) and TLS-verified via
  pip, but not hash-pinned per-wheel; hash-pinning is a hardening
  follow-up.
- **Benchmarks** vs pinned OpenClaw/Hermes (Phase D) are not yet run;
  no superiority claim is made until measured.
- **Physical tablet work** (real ADB audit, board ID, FEL, image
  build, microSD write, boot test) needs the hardware and explicit
  operator authorization per step.
