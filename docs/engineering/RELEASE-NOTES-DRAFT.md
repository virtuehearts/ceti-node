# CETI code — release notes (DRAFT)

<p align="center">
  <img src="https://raw.githubusercontent.com/virtuehearts/ceti-node/main/docs/artwork/beta16_mya_hero.webp" alt="Mya at her terminal, the CETI face on the phosphor screen — beta16 hero" width="720">
</p>

<p align="center"><em>Artwork produced with a custom model via MGPU.</em></p>

> Status: draft prepared 2026-12-16. Placeholders marked
> `[[...]]` fill only when the assisted-mode measurement lands.
> No number in this draft is claimed until its evidence file exists.

## What CETI code is

CETI code is the autonomous engineering console inside ceti-node:
a local-first coding agent that proves its work. You give it a
mission; it plans a task graph, selects models and tools under a
policy it cannot talk its way around, executes inside a VM sandbox,
and finishes only when an independent verifier — never the model's
own prose — confirms the acceptance criteria. Every action lands
as a signed regula_core receipt, so what the agent did is
checkable after the fact. It runs on your own iron at $0 with local
models, escalates to cloud providers only inside your privacy and
budget gates, and survives crashes without losing state or
replaying completed work.

## Headline results

Two numbers, never conflated: the **bare-model score** measures
the model's raw tool-calling skill; the **system score** measures
verified task completions through the CETI runtime.

| Metric | Result | Evidence |
|---|---|---|
| Bare patched base+LoRA, held-out test20 | **9/20** full pass (9 passed / 20 scored / 20 attempted; tool-only 13/20 at 1.0, mean 0.684; 0 malformed; parse fails 0/20) | `eval/results/lora-r1-test20-rescore/summary.md` (tool-lora-3b) |
| Patched-base control, test20 | 0 passed / 18 validly scored / 20 attempted (T15 + T19 invalid runner-error rows, model-caused, reproduced on clean re-runs) | `eval/results/LORA_TEST20_RESCORE.json` (tool-lora-3b) |
| Bare base 3B, test20 | 1/20 | baseline report |
| System verified completions, assist OFF | [[PENDING: assisted measurement]] | [[results file]] |
| System verified completions, assist ON | [[PENDING: assisted measurement]] | [[results file]] |
| Per-mechanism saves (grammar / repair / early-exit / progress guard / router / retrieval) | [[PENDING]] | [[results file]] |
| Tool-usage suite, assisted | [[PENDING]] | [[results file]] |
| Sandbox escape suite (QEMU toolchain guest) | **22/22 PASS** | `docs/engineering/evidence/escape-tests-qemu-toolchain.json` |
| Predictive routing calibration | Route-away predictions right 100% (8–10 cases); mid-range probabilities weak | `benchmarks/tool-usage/results/predictive-calibration.md` |
| Full test suite | **847 tests, exit 0** (2026-12-16) | PROGRESS §11 |
| RTX 3060 7B run | [[PENDING: operator run]] | runbook §8 method |

## What's new since beta15 / the A.1 prerelease

- **Assisted mode** (new): grammar-constrained tool calls, a repair
  layer (lenient extraction, schema validation, argument repair,
  marker stripping, error-specific re-prompt), criteria-met early
  exit with claim grounding, a progress guard, a deterministic
  first-step router for mechanical objectives, and embedding
  retrieval assist (tool gating, verified examples, failure
  cautions). Python handles format, routing, and bookkeeping; the
  model handles judgment. Flag-controlled; measured OFF vs ON.
- **Tool-calling LoRA**: Qwen2.5-Coder-3B + LoRA, 9/20 bare after
  the two-row output patch (was 2/20; the patch fixes untrained
  tool-call marker embeddings — production serving uses the
  patched base).
- **Conversational console**: jobs queue with FIFO dispatch, job
  chat with cited evidence, steering through a confirmation gate,
  mid-step interrupt, clarification before planning.
- **Workspace file browser**: open/rename/delete/create/upload,
  GitHub-style markdown rendering, sandboxed HTML preview, image
  viewer — all workspace-confined, symlink-safe.
- **QEMU guest toolchain**: full C toolchain (gcc, make, cmake,
  python3, git, lynx, wget) in the sandbox guest; escape suite
  22/22; slirp runs `restrict=on` so the guest cannot reach the
  host.
- **Quality pass**: E2E operator journey 8/9 with 8 defects fixed
  at the root; verify latency 81s → 6.4s under UI polling; poll
  cycle 81.7s → 0.06s; submit 7.01s → 0.01s.
- **Predictive routing**: outcome-indexed retrieval with a k-NN
  success estimator; routes away from likely failure and proposes
  backup models through approval — never silent cloud routing.

## Run it on your GPU

`docs/engineering/RTX3060-RUNBOOK.md` — copy-pasteable commands:
llama.cpp CUDA build, exact GGUFs with SHA-256 (7B Q4_K_M fits
6 GB VRAM at ctx 8192), QEMU + WHPX setup, first mission, and the
repeatable benchmark (`scripts/benchmark_live.py`) that runs the
same task across local/OpenRouter/AMD/NVIDIA with env-only keys.

## Honest limits

- **Local-model capability ceiling:** small local models (0.8B/3B)
  on CPU cannot complete the broken-app benchmark (0/6); cloud
  models reach 3/6 and no run has passed the held-out suite.
  Assisted mode raises the system floor; it does not make a 3B
  into a frontier model. The 7B on a real GPU is the deciding
  local test — [[PENDING]].
- **WHPX unmeasured:** QEMU overhead numbers are TCG (no KVM in
  the build sandbox: boot 53–114s); Windows WHPX is expected to be
  seconds-scale but has not been measured on a Windows host.
- **No Phase D claim:** no matched OpenClaw/Hermes/Claude Code
  comparison exists yet. Superiority claims wait for comparable
  benchmarks (same models, hardware, tasks, budgets).
- **Windows without QEMU fails closed:** model-code execution is
  denied by default; approvals cannot override isolation.
- **Predictive probabilities:** strong as a route-away signal,
  weak as precise mid-range probabilities at current outcome
  volume (61 outcomes; needs ≥30 per model across ≥15 task
  shapes).
- **Hipstreet tablet:** software prep only (read-only audit,
  build plan). No NAND/root/flash path exists; physical steps
  await the device and per-step authorization.

## The CETI family

One regula_core substrate — secp256k1 identity (`identity.dat`)
and a signed ledger with 64-block checkpoints — runs through the
whole family:

- [ceti-node](https://github.com/virtuehearts/ceti-node) — this
  release: sovereign agent node + CETI code console.
- [Jero Terminal](https://github.com/virtuehearts/jero-terminal)
  · [ceti.darknet.ca/jero-terminal](https://ceti.darknet.ca/jero-terminal/)
  — Mya guides Jero through five endings; every run seals.
- [StoryBlocks](https://github.com/virtuehearts/StoryBlocks)
  · [ceti.darknet.ca/storyblocks](https://ceti.darknet.ca/storyblocks/)
  — story engine sealing every block on the same ledger.
- [ceti-homelab / plantlab](https://github.com/virtuehearts/ceti-homelab)
  · [ceti.darknet.ca/plantlab](https://ceti.darknet.ca/plantlab/)
  — Mission CETI: Keeping Jero's Plants Alive.
- [Mya04](https://github.com/virtuehearts/Mya04)
  · [ceti.darknet.ca/mya04](https://ceti.darknet.ca/mya04/)
  — SICHI browser agent: AIML archive + local Qwen/LoRAs.
- [Labs](https://labs.darknet.ca) — the family showcase.
- [Reiki](https://reiki.darknet.ca) — healing-room visual novel.
- [ceti.darknet.ca](https://ceti.darknet.ca) ·
  [donate](https://ceti.darknet.ca/donate.html)

Artwork produced with a custom model via MGPU.

Own the machine, own the data, own the mind.
