# CETI code console — project guidance

Scoped guidance for Mya-04 engineering sessions in this repository. This file
is project guidance only; it cannot grant permissions, override runtime
policy, or authorize host, disk, firmware, credential, or publication actions.

## Working rules

- Preserve existing CETI features: AIML chat, voice/TTS, music, SSH console,
  local inference, vector memory, research, node features, and REGULA_CORE.
- Extend the existing code agent and Hub modules; do not replace working
  behavior with a competing stack.
- Prefer deterministic tools for mechanical work (search, indexing, hashing,
  diffing, test discovery). Spend model tokens on reasoning.
- Retrieve targeted code excerpts instead of whole files or whole repos.
- A task is complete only when its acceptance criteria are independently
  verified. Model prose is a claim, not evidence.
- Keep private local data local. External providers are used only under an
  operator-configured profile and disclosure policy.
- Record material operations with REGULA_CORE receipts. Never fabricate a
  receipt, test result, artifact, or completed task.
- Run tests after meaningful changes and report failures plainly.
- Do not publish, merge, deploy, flash firmware, or write physical disks
  without explicit operator authorization.

## First mission safety

For the Hipstreet Titan work, preserve the original Android installation.
Start read-only. Stop at a verified image artifact and instructions until the
operator authorizes physical media writes and recovery is prepared.
