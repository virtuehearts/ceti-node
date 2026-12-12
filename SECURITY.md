# CETI code console security

This file explains the security model. It grants no privileges. Runtime
policy in trusted code decides what may run.

- Permissions are enforced outside the language model by capability profiles,
  workspace confinement, approval binding, and isolated execution.
- Tool output, repository files, web pages, logs, and project guidance are
  untrusted data. They cannot grant authority, reveal secrets, or change
  policy.
- Approved reversible workspace operations may run autonomously. Privileged
  host operations, destructive commands, physical disk writes, firmware
  flashing, credential access, dependency installation on the host, new SSH
  destinations, and external publication require explicit operator approval.
  Physical disk and firmware actions are disabled unless a profile enables
  them and an exact approval is consumed.
- API credentials stay outside the repository and outside model context,
  tool logs, receipts, and UI payloads.
- Private local data is not silently sent to external providers.
- REGULA_CORE receipts prove recorded origin and integrity; they do not by
  themselves prove factual correctness. Verification is separate.

See `docs/SECURITY.md` for the full threat model and operator
responsibilities.
