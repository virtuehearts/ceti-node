# Hipstreet mission — console wiring (Phase A.1)

The first physical mission, prepared software-side. In the CETI code
console, start a mission with:

**Objective (verbatim):**

> Detect my attached Hipstreet tablet, research its hardware, compile
> a compatible Linux operating system, test everything possible and
> prepare a bootable image. Use my RTX 3060 and only use OpenRouter
> when necessary.

**Budget preset:** Deep Engineering (long-running, many tool runs).
Cloud escalation only under an operator profile that allows external
providers; the default local profile keeps everything on the RTX 3060
box. Tablet identifiers leave the machine only if the operator
explicitly allows host diagnostics for that provider.

## What the harness does automatically

1. **Deterministic prerequisite pass** (zero inference tokens):
   host detection → capability ensure (`adb`, ARM cross-gcc, `dtc`,
   `mkimage`, `qemu-arm`) → tablet detection (`adb devices -l`) →
   read-only ADB audit. With no tablet attached, detection records
   the honest empty result and the physical steps below — it never
   invents a device.
2. **Hardware identification** fills
   [HARDWARE-REPORT-TEMPLATE.md](HARDWARE-REPORT-TEMPLATE.md) from
   audit evidence. Build-string hypotheses (A13 / 86VS / 512 MB)
   stay labelled HYPOTHESIS until live output confirms them.
3. **Research** completes the [sunxi_research.md](sunxi_research.md)
   checklist against CONFIRMED rows only.
4. **Build** follows [build_plan.md](build_plan.md) in the isolated
   workspace: pinned sources, ARMv7 cross-toolchain (capability
   install), U-Boot + kernel + Alpine rootfs, image assembled as a
   **file artifact** with an
   [image_manifest.py](image_manifest.py) manifest (component hashes,
   image checksum, build provenance). Reproducible rebuild must
   reproduce the checksum.
5. **Verification** runs the mission's confirmed acceptance criteria
   independently (below). Model prose is a claim, not evidence.

## Proposed acceptance criteria (operator confirms in the console)

The console's criteria proposer drafts these; the operator edits
before starting:

- `capability:adb` — ADB available for the audit.
- `file:artifacts/tablet-detection.json` — detection evidence recorded.
- `file:artifacts/adb-audit.md` — read-only audit report exists.
- `contains:artifacts/report.md:## ` — structured mission report.
- `file:artifacts/report.md` — report artifact present.
- `receipt` — REGULA receipt chain verifies for the mission.

Image-build criteria are added only after the hardware verdict
(CONFIRMED SoC/board/DRAM/LCD), e.g. an image-manifest file check and
a reproducible-checksum command. No criterion ever requires a device
write.

## Hard stops (this work package)

- No NAND modification, no rooting, no flashing, no physical storage
  writes — these code paths do not exist in CETI tooling and policy
  denies disk/firmware actions outright.
- The deliverable stops at a verified image **artifact** plus written
  boot-test instructions.
- Every physical step (USB-debugging authorization, audit run, FEL
  check, manual microSD write, boot test) needs the tablet attached
  and Jero's per-step authorization, recorded in the mission.

## Sandbox status (2026-12-12)

`adb devices` in the development sandbox returns an empty list — no
tablet is attached, recorded honestly. The software pipeline
(detection, audit dry-run, research plan, build plan, manifest
tooling, mission wiring) is ready; the physical steps await the
tablet and the RTX 3060 laptop.
