# Release screenshot shot list

Numbering continues the existing sequence in
`docs/engineering/screenshots/` (last: 27). All shots 1440×900,
local Playwright Chromium
(`~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome`)
via `~/workspace/venvs/preview/bin/python`, Hub on
`http://127.0.0.1:8891/` with the engineering data dir pointed at
the mission under capture. Capture driver:
`scripts/capture_release_shots.py`.

Result-bearing shots must show **real** assisted-mode results —
no scripted-provider stand-ins. Capture them the moment the
assisted measurement lands; coordinate box windows with the
assisted worker (it owns the model server).

| # | File | Shot | Depends on results? | Status |
|---|---|---|---|---|
| 28 | `28-release-code-tab.png` | Code tab default view (Chat default on fresh load, code tab right of Chat, console panels) | No — UI only | Ready to capture when Hub window opens |
| 29 | `29-release-provider-manager.png` | Provider manager with a verified connection test (tool_calling/structured_output verified, real telemetry) | No — UI + live provider test | Ready |
| 30 | `30-release-assisted-midrun.png` | Assisted mission mid-run: tool events streaming, assisted telemetry visible (grammar/repair/router events, tokens, tok/s) | **Yes — assisted measurement** | Waiting on results |
| 31 | `31-release-verified-complete.png` | Verified completion: criteria green, REGULA receipts verified, final state | **Yes — assisted measurement** | Waiting on results |
| 32 | `32-release-jobs-queue.png` | Jobs queue: Running / Waiting on you / Queued (FIFO positions) / Completed | No — UI only (seeded jobs acceptable if labelled in capture log) | Ready |
| 33 | `33-release-job-chat.png` | Job chat answer with citation chips resolving to evidence | Partially — needs a real completed job to cite | Waiting on a real assisted job |
| 34 | `34-release-file-browser.png` | File browser with a markdown file rendered GitHub-style | No — UI only | Ready |
| 35 | `35-release-qemu-compile.png` | QEMU guest compiling C (`run_console` exit 0, guest stdout, `network: none`) | No — deterministic guest run (no model needed) | Ready when a QEMU window opens |

Existing shots retained for the release gallery: 01 console
default, 06 mission mid-run, 07b verified, 08 test suite,
11 jobs queue, 12 job chat, 15/16 file browser, 22 assist
telemetry, 23 backup proposal, 24–27 E2E set. The 28–35 set
refreshes the headline surfaces at release state; 30/31 replace
06/07b as the lead result shots once captured.

Capture order when the window opens: 28, 29, 32, 34, 35 (UI-only
batch), then 30 → 31 → 33 against the assisted measurement's
headline job (patched base+LoRA, assist ON) so the receipts and
citations in frame are the real measured run.
