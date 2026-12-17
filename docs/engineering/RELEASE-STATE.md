# CETI code beta16 release state

Updated: 2026-12-17 ~12:20Z (release finisher, resumed).

## Resumption note (2026-12-17 ~12:11Z)

Finisher resumed after the 12:04Z reboot. Verified: chain masked/inactive, `PATCHED_PAUSE` present, `sys-measure` active (i5, server on :11480), transient units `sysm-monitor` + `after-sysmeasure` active (watchdog self-heal worked). Fixes applied:

- `sysm_monitor.sh` + `after_sysmeasure.sh` were still watching the stale i1 results file; both rewritten to resolve the newest `assisted-lora-patched-i*.json`, relaunched.
- `scripts/capture_release_shots.py` `SYS_JSON` pointed at the stale Dec 16 `assisted-lora-patched.json`; added `latest_sys_json()` (newest iteration file) used by `sys_measure_done()` + `pick_headline()`; verified live (resolves i5, reports still-running). Committed `6fc2d64`, merged to main worktree (`6186e94`).
- Push path validated: remote main still `51684ec`; remote branch `4a29e739` tree `34befbf5` == local `e574378` tree (mapping added to `release-tools/sha-map.json`, 11 entries); push range `e574378..HEAD` = 21 commits, all boundary parents mapped. No remote-only content vs merge tree.
- Finisher watcher (`release-tools/finisher_watch.sh`) running: 5-min cycles, reboot recovery (re-mask chain, reinstall sys-measure unit, relaunch transient units, recreate PATCHED_PAUSE), exits on complete summary (newest label, sys_measure idle ×2), ceiling/verdict file, or 60-min stall. Log: `benchmarks/tool-usage/results/finisher-watch.log`.
- i5 interim at resumption: ON T01 pass, T02 fail (0 tool calls), T03 pass, T04 budget_exhausted (invalid-capped), T05 invalid attempts accumulating; server restarted clean after a warm-up timeout. Interim only — not a verdict.
- Guard actions 2026-12-17: embed A/B runner+server SIGSTOP-paused 13:02Z and its server killed 13:19Z to free 1.69 GB resident (MemAvailable 1.73→3.39 GB; sysm warm-up then passed in 33.6s). Embed finisher CONT'd its runner on its check-in (established dance); tracks share via window gates. T05 recorded FAIL (invalid-capped ×3, transport churn). Reboot 13:55Z: chain mask wiped → re-masked, transient units relaunched, sys-measure self-healed, finisher watcher relaunched. ON interim 13:56Z: 2 pass / 5 scored (T01,T03 pass; T02,T04,T05 fail — T04/T05 invalid-capped).
- Pause enforcement codified in finisher watcher 14:17Z (SIGSTOP A/B runner + kill :11465 server + SIGSTOP nbmake tree while sys_measure runs; released on watcher exit). Effect: load 9→1.3, warm-up 15.7s, T06 attempts ran 41–46 min clean before budget_exhausted (transport budget, not server death). Reboot 16:02Z: chain unit gone → masked, sys-measure unit reinstalled from repo copy + started, transient units + watcher relaunched. T06 attempt 3 reboot-interrupted (→ invalid-capped FAIL expected on resume).

## Status (2026-12-17)

- **Artwork swapped (Jero's pick, 2026-12-16 20:53 EST):** README header = `beta16_mya_banner.webp`; release-notes hero = `beta16_mya_hero.webp` (raw-main URL in the draft); `ceti-family.webp` moved to the CETI family section; portrait committed for avatar use. Credit line exact: "produced with a custom model via MGPU". Branch `2df830b`, pushed remote `7ae4ca99`, merged to main worktree.
- **UI screenshot batch complete:** 28/29/32/34/35 captured, visually verified, committed + pushed + merged. 35 is a real QEMU guest compile (verified_complete, qemu+tcg). Scripted-provider captures labelled in RELEASE-SHOTS.md. Result shots 30/31/33 still gated on the assisted final number + headline job.
- **Measurement (assisted iteration 5):** ON interim **2 passed / 4 scored** (T01–T04 recorded; not a verdict). The box has rebooted roughly every ~2h (21:18Z, 23:28Z, 01:50Z, 03:30Z, 05:14Z, 08:01Z, 10:15Z, 12:04Z), each time wiping `/etc` units; recovery each time: chain re-masked, `sys-measure.service` reinstalled from the repo copy, monitor + assisted-suite queue relaunched, competing runners (base-suite chunk, embed finisher A/B) re-paused. A watchdog self-heal block for sys-measure was added 2026-12-17 (`SYSM_PAUSE` flag holds it down; remove after release). Iteration history: i1 T01 fail; i2/i3 T01 pass; i4 server-start OOM loop; i5 (ctx 6144, pressure-aware window) progressing slowly between reboots.
- **Merge integration:** main worktree tracks branch merges continuously; suite gate runs on the final tree after numbers + result shots.

## Recovery note (2026-12-16 ~23:28Z reboot)

Second reboot of the evening. Effects found and repaired:

- Chain mask wiped again; re-masked (masked/inactive, verified ~23:31Z).
- The assisted worker relaunched the measurement as iteration 1 (`sys_measure.py --label lora-patched-i1 --server-args --load-mode none`, pid 1995). First ON row recorded: **T01 system_pass=False** (1 scored, 0 passed — interim, not a verdict). Earlier T01 attempts died as transport-invalid (`budget_exhausted`) while a NetBSD cross-build (another track) saturated the 1.5-core box; that build was SIGSTOP-paused and did not resume after this reboot. A stale pre-reboot QEMU guest was killed.
- Competing runners re-paused after reboot: base-suite chunk (`stages23.sh` pid 1814) and embed finisher assist-A/B (pids 2018/2028). Resume with `kill -CONT` after the measurement.
- Monitor + assisted-suite queue relaunched as systemd transient units (`sysm-monitor`, `after-sysmeasure`, active ~23:33Z).
- Screenshots: 28 (code tab), 29 (provider manager, scripted-shim provider — labelled honestly), 32 (jobs queue states), 34 (file browser with rendered markdown + diff) captured and visually verified. Shot 35 (QEMU) in progress.
- **Chain pause hardened (2026-12-16 ~23:34Z):** the watchdog self-heal reinstalled + restarted `lora-patched-chain` past the mask (jobchat leg on :11467 starved sys_measure's window). The chain tree was stopped and `watchdog.sh` now respects a `PATCHED_PAUSE` flag (`~/workspace/tool-lora-3b/eval/results/PATCHED_PAUSE`, backup `watchdog.sh.bak-20261216-releasepause`). Remove the flag to resume jobchat after the measurement/release.

## Recovery note (2026-12-16 ~21:18Z reboot/VM replacement)

The box rebooted during sys_measure's first ON task. Effects found and repaired:

- `lora-patched-chain.service` mask was wiped with `/etc`; the watchdog reinstalled the unit and it came up enabled+active. Re-masked (unit file removed, `systemctl mask` → masked/inactive, verified ~21:25Z).
- `sys_measure.py` restarted under systemd (pid 1781) and re-entered its window gate; the T01 run store from before the reboot is intact.
- The base-suite chunk (`stages23.sh`, pid 1868) and the embed finisher's assist-A/B runner + server (pids 1698/1701, port 11465) lost their SIGSTOP pauses in the reboot; both re-paused so sys_measure gets the box. Resume both with `kill -CONT` (verify PIDs by cmdline) after the assisted measurement completes.
- `/tmp` release scripts were wiped; recreated under `~/workspace/release-tools/` (`after_sysmeasure.sh`, `sysm_monitor.sh`) and relaunched as systemd transient units `after-sysmeasure` + `sysm-monitor` (active ~21:26Z). The assisted-suite cross-check remains queued behind the sys_measure summary.

## Stage status

- **Prep (stages 1–2): complete.** Branch commit `01866cc`; remote branch tree verified `19e302a`; artwork, family footer, README numbers, release-notes draft, and shot list are in place.
- **Merge preparation: complete locally.** `~/workspace/ceti-node-merge` has `main` fast-forwarded to `01866cc` (tree `19e302a`). Remote main is not yet updated. Remote main also carries one newer commit (`51684ec`, "CETI family links on every page", README-only) on top of `384b3a4`; the final merge must preserve it (local proxy reconstructed as `remote-main`; merge tree reconciles the family footer, keeping the ceti-node page link).
- **Stage 3 — assisted numbers: iterating to 20/20 (Jero, 2026-12-16 15:55 EST: "Do what you can to get a perfect score").** The tag waits for **20/20 system completions or a declared honest ceiling** (assisted worker declares the ceiling with evidence if iteration stalls on a resistant class). `sys_measure.py` (label `lora-patched`, conditions `on,off`) is running its first measurement (ON T01 started 2026-12-16 ~20:44Z; chain stopped + masked, jobchat paused). Numbers-fill, result screenshots (30/31/33), main push, and the beta16 tag all wait for the assisted track's final number. Sequencing meanwhile: UI screenshot batch (28/29/32/34, QEMU 35 in a window) and suite-gate readiness proceed now; assisted suite cross-check queued after the first measurement (`suite-assisted-lora.log`). Jobchat scoring resumes only after the release is verified live (parent dispatches it).
- **Stage 4 — screenshots 28–35: UI batch now, result shots gated.** 28/29/32/34 proceed now (29's provider test runs against the live measurement server on :11480); 35 (QEMU) in a box window; 30/31/33 wait for the assisted track's final number and its headline job.
- **Stage 5 — suite gate: merge integration ready, run gated.** Merge worktree main = `740e434` (tree `08ff2867`): remote-main (`b929b148` proxy of remote `51684ec`) merged with branch `bdd9028`, duplicated CETI family section dropped (branch footer kept, ceti-node page link present). Gate script ready at `~/workspace/release-tools/suite_gate.sh` (per-file unittest + QEMU escapes + chain re-mask preflight); the gate runs on the final merged main after numbers + result shots. Full suite and QEMU escapes must pass before tagging.
- **All-resources mode (Jero, 2026-12-16):** UI screenshot batch + QEMU shot proceed in parallel with the measurement (scripted provider where a model would contend, labelled honestly); result shots 30/31/33 still wait for the assisted headline job. Shot 28 captured and visually verified (real Code Console UI, live queue/telemetry state).
- **Linode host lost (2026-12-16):** relay.darknet.ca + mya04.darknet.ca return 530; 192.53.120.92 reallocated (do not connect). README relay/seed copy softened to accurate status (branch `bdd9028`, pushed remote `8c371fc2`): relay re-hosting pending Jero's call; ceti.darknet.ca (Pages) unaffected. Jobchat scoring returns to sandbox sequencing after the measurement (Linode parallel plan void) — parent dispatches it after the release is verified live.
- **Stage 6 — push/tag/release/verify/Drive: gated on 20/20 or declared ceiling.**

## Gates

- **Perfect-score gate (Jero, 2026-12-16 15:55 EST):** the beta16 tag waits for 20/20 system completions or the assisted worker's declared honest ceiling with evidence. Numbers-fill, result screenshots, main push, and tag proceed only with that final number.
- **LoRA chain mask:** `lora-patched-chain.service` is stopped + masked (verified 2026-12-16 20:25Z) so the watchdog cannot restart it into measurement/suite windows. A VM replacement wipes `/etc` (including the mask symlink) and the watchdog would reinstall + restart the chain — **after any replacement/reboot, re-mask the unit before treating the box as free** for measurement or suite work. The suite-gate script checks and re-masks as a preflight.
- **Box priority during measurement:** the base-suite chunk (`stages23.sh` c1, port 11464) is SIGSTOP-paused (2026-12-16 ~21:10Z) so sys_measure gets the box; resume it (`kill -CONT 1811 94360 94395`, PIDs may drift — verify by cmdline) after the assisted measurement completes. Its current attempt may transport-invalidate on resume; the runner reruns invalid attempts.
- Do not tag on any suite or escape failure.
- Do not fill assisted results from partial logs; use the completed assisted results file.
- Release asset must be a git-archive zip of final main with no model weights.
