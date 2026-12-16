# CETI code beta16 release state

Updated: 2026-12-16 (release finisher).

## Stage status

- **Prep (stages 1–2): complete.** Branch commit `01866cc`; remote branch tree verified `19e302a`; artwork, family footer, README numbers, release-notes draft, and shot list are in place.
- **Merge preparation: complete locally.** `~/workspace/ceti-node-merge` has `main` fast-forwarded to `01866cc` (tree `19e302a`). Remote main is not yet updated. Remote main also carries one newer commit (`51684ec`, "CETI family links on every page", README-only) on top of `384b3a4`; the final merge must preserve it (local proxy reconstructed as `remote-main`; merge tree reconciles the family footer, keeping the ceti-node page link).
- **Stage 3 — assisted numbers: in flight.** `sys_measure.py` (label `lora-patched`, conditions `on,off`) is unblocked: the patched chain is stopped + masked (jobchat paused by the LoRA worker), and the measurement's window gate is cycling against a coexisting base-suite chunk (`stages23.sh`, port 11464) — orphan-grace + RAM gates handle coexistence; per-task checkpoints land in `assisted-lora-patched.json`. No assisted numbers have been filled or claimed. Sequencing after sys_measure: assisted tool-usage suite cross-check (queued, `suite-assisted-lora.log`), then the screenshot session, then final numbers fill. Jobchat scoring resumes only after the release is verified live (parent dispatches it).
- **Stage 4 — screenshots 28–35: pending.** Result-bearing shots 30/31/33 wait for the real assisted headline job.
- **Stage 5 — suite gate: pending.** Full suite and QEMU escapes must pass on the final merged main before tagging.
- **Stage 6 — push/tag/release/verify/Drive: pending.**

## Gates

- **LoRA chain mask:** `lora-patched-chain.service` is stopped + masked (verified 2026-12-16 20:25Z) so the watchdog cannot restart it into measurement/suite windows. A VM replacement wipes `/etc` (including the mask symlink) and the watchdog would reinstall + restart the chain — **after any replacement/reboot, re-mask the unit before treating the box as free** for measurement or suite work. The suite-gate script checks and re-masks as a preflight.
- Do not tag on any suite or escape failure.
- Do not fill assisted results from partial logs; use the completed assisted results file.
- Release asset must be a git-archive zip of final main with no model weights.
