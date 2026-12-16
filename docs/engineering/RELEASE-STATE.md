# CETI code beta16 release state

Updated: 2026-12-16 (release finisher).

## Stage status

- **Prep (stages 1–2): complete.** Branch commit `01866cc`; remote branch tree verified `19e302a`; artwork, family footer, README numbers, release-notes draft, and shot list are in place.
- **Merge preparation: complete locally.** `~/workspace/ceti-node-merge` has `main` fast-forwarded to `01866cc` (tree `19e302a`). Remote main is not yet updated. Remote main also carries one newer commit (`51684ec`, "CETI family links on every page", README-only) on top of `384b3a4`; the final merge must preserve it (local proxy reconstructed as `remote-main`; merge tree reconciles the family footer, keeping the ceti-node page link).
- **Stage 3 — assisted numbers: iterating to 20/20 (Jero, 2026-12-16 15:55 EST: "Do what you can to get a perfect score").** The tag waits for **20/20 system completions or a declared honest ceiling** (assisted worker declares the ceiling with evidence if iteration stalls on a resistant class). `sys_measure.py` (label `lora-patched`, conditions `on,off`) is running its first measurement (ON T01 started 2026-12-16 ~20:44Z; chain stopped + masked, jobchat paused). Numbers-fill, result screenshots (30/31/33), main push, and the beta16 tag all wait for the assisted track's final number. Sequencing meanwhile: UI screenshot batch (28/29/32/34, QEMU 35 in a window) and suite-gate readiness proceed now; assisted suite cross-check queued after the first measurement (`suite-assisted-lora.log`). Jobchat scoring resumes only after the release is verified live (parent dispatches it).
- **Stage 4 — screenshots 28–35: UI batch now, result shots gated.** 28/29/32/34 proceed now (29's provider test runs against the live measurement server on :11480); 35 (QEMU) in a box window; 30/31/33 wait for the assisted track's final number and its headline job.
- **Stage 5 — suite gate: readiness done, run gated.** Gate script ready (per-file unittest + QEMU escapes + chain re-mask preflight); the gate runs on the final merged main after numbers + result shots. Full suite and QEMU escapes must pass before tagging.
- **Stage 6 — push/tag/release/verify/Drive: gated on 20/20 or declared ceiling.**

## Gates

- **Perfect-score gate (Jero, 2026-12-16 15:55 EST):** the beta16 tag waits for 20/20 system completions or the assisted worker's declared honest ceiling with evidence. Numbers-fill, result screenshots, main push, and tag proceed only with that final number.
- **LoRA chain mask:** `lora-patched-chain.service` is stopped + masked (verified 2026-12-16 20:25Z) so the watchdog cannot restart it into measurement/suite windows. A VM replacement wipes `/etc` (including the mask symlink) and the watchdog would reinstall + restart the chain — **after any replacement/reboot, re-mask the unit before treating the box as free** for measurement or suite work. The suite-gate script checks and re-masks as a preflight.
- **Box priority during measurement:** the base-suite chunk (`stages23.sh` c1, port 11464) is SIGSTOP-paused (2026-12-16 ~21:10Z) so sys_measure gets the box; resume it (`kill -CONT 1811 94360 94395`, PIDs may drift — verify by cmdline) after the assisted measurement completes. Its current attempt may transport-invalidate on resume; the runner reruns invalid attempts.
- Do not tag on any suite or escape failure.
- Do not fill assisted results from partial logs; use the completed assisted results file.
- Release asset must be a git-archive zip of final main with no model weights.
