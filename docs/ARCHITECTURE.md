# CETI architecture — a host with plugin slots

CETI's code console is organized like a DAW (digital audio
workstation): a host that owns the timeline, the mixer, and
the master bus, with plugin slots for everything that makes
or transforms signal. The metaphor is not decoration — each
slot maps to a real interface in `hub/engineering/`, and the
host enforces the same contract for every plugin: declare
capabilities, run sandboxed, never self-grant privileges,
and produce a receipt for every material action.

```
                        ┌─────────────────────────────────┐
   instruments ───────► │  ROUTER (mixer / patchbay)      │
   (inference engines)  │  WORKER · REASONER · VERIFIER   │
                        │  channels, escalation sends     │
                        └──────────────┬──────────────────┘
   effects ───────────►  tools + skills (plugin rack)     │
                        ┌──────────────▼──────────────────┐
   output stages ─────► │  EXECUTOR (sandbox backends)    │
   (shells/sandboxes)   │  Landlock · QEMU · restricted   │
                        └──────────────┬──────────────────┘
                        ┌──────────────▼──────────────────┐
   master bus ────────► │  REGULA_CORE (verification +    │
                        │  signed receipts; nothing counts│
                        │  as output until it passes)     │
                        └─────────────────────────────────┘
   missions = tracks on the timeline (jobs → task graph)
```

## The host

The host is the engineering runtime
(`hub/engineering/runtime.py`) plus its durable store
(`store.py`, SQLite under `data/autonomy/`). The host owns:

- **Mission state** — jobs, task graphs, messages, budgets,
  leases, heartbeats. Persisted; survives crashes and model
  switches. Mya-04's identity (system prompt, persona,
  memory) lives in host state, not in any model.
- **The cycle** — OBJECTIVE → PLAN → TASK GRAPH → SELECT
  MODEL → SELECT TOOL → AUTHORIZE → EXECUTE → OBSERVE →
  VERIFY → CHECKPOINT → CONTINUE.
- **Budgets** — calls, tokens, cost, seconds, tool
  executions, retries, concurrent workers; presets Quick /
  Standard / Deep / Custom. Budget exhaustion checkpoints
  and pauses; it never silently resets.
- **Policy** (`policy.py`) — the permission authority,
  outside the LLM. Tool categories, digest-bound one-use
  approvals, workspace confinement, untrusted-content
  fencing, and unconditional denial of disk/firmware
  actions.

## Plugin slots

### Instruments — inference engines

Providers are instrument plugins: each declares what it can
play (model, context limit, tool-calling capability,
structured output, prices, role hint) and the host decides
when it sounds.

- Registry: `providers.py` (`ProviderStore`, persisted
  `providers.json`, 0600, key *names* only — never values).
- Kinds: `local_llama`, `ollama`, `openrouter`, `nvidia`,
  `orcarouter`, `amd`, `custom` (OpenAI-compatible).
- Capability probing: `inference.model_capabilities`
  verifies tool calling and structured output with a real
  probe request; unverified capabilities are labelled
  unverified.
- Health: `inference.service_health` /
  `detect_llama_server` / `gpu_backends` — real probes of
  ports and processes; telemetry is never fabricated.

### The mixer — router and channels

`router.py` is the patchbay. Three channel strips:

- **WORKER** — small local models for routine work.
- **REASONER** — stronger local or (operator-permitted)
  cloud models for hard problems.
- **VERIFIER** — deterministic verification, with advisory
  model review (`model_review`) that can never mark work
  verified.

Escalation sends route signal from WORKER to REASONER when
triggers fire: repeated tool-parse failures, loop detection,
unresolved compile failures, missing capability, context
overflow. Switching happens mid-mission without restarting
the task: messages, task state, and budgets carry over, and
the switch is recorded (`model_switch` event + usage rows
with `switched_from`). The privacy gate is a hard insert on
the cloud send: private local data goes to an external
provider only under an operator-configured profile and
disclosure policy, as targeted excerpts.

### Effects — tools and skills

Tools (`tools/`) are effect plugins: each declares a name,
argument schema, policy category, and idempotence. The host
authorizes every call against policy before execution,
journals it, runs it through the executor, and receipts the
result. Skills (`skills.py`) are operator-authored
procedures loaded into context as untrusted guidance text —
they advise; they never grant privileges.

Worker backends (`worker_backends.py`) are a special effect
class: whole engines hosted inside the host. The Mya agent
(Jero.os.001) runs as a worker backend — its brain, persona,
and memory stay its own, while its model calls route through
the console router and its shell/file executions run through
the console executor under console policy and receipts. A
worker's summary is a claim; the master bus decides.

### Output stages — shells and sandboxes

`executor.py` is the output stage; `sandbox.py` and
`qemu_sandbox.py` are its interchangeable backends:

- **Landlock + netns + seccomp** (Linux): kernel-enforced
  filesystem confinement, network namespace, and syscall
  filtering for untrusted execution.
- **QEMU guest** (Windows primary, works on Linux too):
  untrusted code runs in a VM; only the job workspace and a
  control directory are shared (virtio-9p); network off by
  default. Warm guest per workspace.
- **Restricted subprocess**: argv-only, scrubbed env,
  process-group kill, rlimits — honestly labelled, never
  presented as genuine isolation.

Backend selection (`CETI_SANDBOX=auto|landlock|qemu|
restricted`): auto prefers Landlock, then QEMU, then
restricted. Tools that require isolation fail closed when no
genuine backend is available — on Windows that means QEMU
or an explicit operator opt-in
(`allow_unsandboxed_execution` + per-action approval);
Windows Job Objects provide resource containment only and
are never labelled isolation.

### The master bus — REGULA_CORE

Everything that counts as output passes the master bus:
the deterministic verifier (`verifier.py`) checks acceptance
criteria independently of the model, and `receipts.py`
issues signed REGULA receipts (`engineering_receipt`
payloads, canonical-JSON SHA-256, idempotency keys, tamper
detection). Model prose is a claim (`reported`); only
verifier success produces `verified_complete`. Procedural
memory is written only after verification, so the host
learns from proven work, not from assertions.

## The plugin contract

Every plugin in every slot obeys the same contract:

1. **Declare** — capabilities, categories, and limits are
   declared up front (provider records, tool specs,
   capability manifests). Undeclared capability is
   unavailable capability.
2. **Host authorizes** — policy decides outside the plugin
   and outside the LLM. Plugins never grant themselves
   privileges; approvals are digest-bound, expiring, and
   one-use.
3. **Sandboxed execution** — plugin code that executes
   (tools, shells, worker engines) runs under the executor's
   isolation. Untrusted content (web pages, repo files, tool
   output) is data, never instructions.
4. **Receipted actions** — material actions produce REGULA
   receipts with policy decision, exit status, and artifact
   hashes. Claims and verified facts stay distinct.
5. **Budgeted** — inference and tool use draw from the
   mission budget; exhaustion pauses for operator
   authorization. Heartbeats and health probes never consume
   inference tokens.
6. **Honest telemetry** — unknown or unavailable is reported
   as such. A plugin that cannot verify a capability says
   so; the console shows the real state and the fix.

## Missions as tracks

A mission (job) is a track: a task graph laid over time,
with checkpoints at every verified step. Tracks can be
paused, resumed, steered, and cancelled; child tracks
(delegated jobs) inherit intersected profiles and budget
slices. Crash recovery replays the timeline from durable
state: completed operations are not repeated, uncertain
operations reconcile as `unknown`, and the receipt chain
verifies end to end.

## Where the metaphor stops

The DAW framing describes signal flow and plugin discipline;
it does not imply audio-style real-time guarantees. CETI is
a batch engineering system: latency is dominated by model
inference, isolation backends have real overheads (measured
in the benchmark reports), and the master bus is a
verification gate, not a limiter. The console UI reflects
the metaphor only where the machinery exists: channel strips
for the three roles, the provider rack, budget meters, and
the receipt stream.
