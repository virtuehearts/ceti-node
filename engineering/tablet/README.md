# Hipstreet Titan — first CETI autonomy mission

Mission, as given by the operator:

> "Mya, detect my attached Hipstreet tablet, research its hardware,
> compile a compatible Linux operating system, test everything possible
> and prepare a bootable image. Use my RTX 3060 and only use OpenRouter
> when necessary."

Framing, fixed for this mission:

- **Local RTX 3060 first.** OpenRouter (or any cloud provider) only when
  necessary *and* authorized under the job's provider profile.
- **Progress preserved across restarts.** Every step lands in the
  autonomy store with evidence; a restart resumes, it does not restart
  the mission from zero.
- **Actual results, not instructions.** The deliverable is audited
  hardware facts, a built and checksummed image artifact, and test
  evidence — not a list of steps for the operator to perform, dressed up
  as a result.
- **Original Android preserved.** Nothing in this mission overwrites the
  tablet's NAND/flash or its Android installation.

Status: **software groundwork only.** The physical tablet is not in the
development sandbox. Everything in this directory is preparation —
audit tooling, research plan, build plan — that runs safely without the
device. Physical steps are listed explicitly at the end and remain
undone until the operator runs them with the hardware attached.

CETI-node — from sovereign AI terminal to sovereign autonomous workstation.

## Device: knowns and hypotheses

Operator-supplied identification (treat as the mission's starting facts):

- Model: Hipstreet Titan **HS-7DTB4A-4GB**
- Android: **4.2.2**, kernel **3.0.8+**
- Build: `A13_86VS_M758C1_1309275.20131011`

Hypotheses — **not facts until the audit confirms them**:

- SoC: Allwinner A13 (ARMv7, single-core Cortex-A8 class)
- Board family: INet 86VS (suggested by the build string)
- RAM: 512 MB
- Storage: 4 GB NAND (suggested by the model suffix)

The build string *suggests* an Allwinner A13 / 86VS-family board, but
build strings can be reused across board revisions. No kernel, device
tree, or bootloader choice is made from the string alone. The audit
([`adb_audit.py`](adb_audit.py)) exists to replace these hypotheses with
evidence.

## Mission plan

### Phase 0 — safety gates (before anything touches hardware)

All of these must hold before any physical step:

- [ ] Original Android preserved: no step in this mission writes to
      NAND/flash. Boot testing, when it happens, is from microSD.
- [ ] Recovery path understood *before* it is needed: how to return to
      stock Android (normal boot without the SD card), and what FEL /
      recovery modes the board exposes (to be verified from audit +
      research, see [`sunxi_research.md`](sunxi_research.md)).
- [ ] Audit tooling proven read-only: `adb_audit.py` tests pass; the
      script contains no device-write command (verified by test).
- [ ] Operator present for every physical step. No unattended hardware
      actions.

### Phase 1 — read-only hardware audit (physical; pending hardware)

- [ ] Enable USB debugging on the tablet; authorize the host PC.
- [ ] Run `adb_audit.py --execute --serial <serial>` (dry-run first).
- [ ] Review `HARDWARE.md` + JSON evidence: SoC/board identifiers, CPU,
      RAM, partitions, mounts, kernel, build fingerprint.
- [ ] Resolve or explicitly carry forward every "unresolved question"
      the audit emits (DRAM size/timing, LCD panel, touch controller,
      Wi-Fi chip, audio codec, SD slot wiring, FEL access).

### Phase 2 — compatibility research (software; can start from audit output)

- [ ] Complete the source checklist in
      [`sunxi_research.md`](sunxi_research.md): Linux-sunxi wiki/board
      pages, U-Boot board support, mainline kernel sunxi status — each
      claim cited to a checked source, each unverified item marked.
- [ ] Decide: existing board support, close-variant support needing a
      new device tree, or unsupported (with evidence for the verdict).
- [ ] Produce a peripheral matrix (LCD, touch, Wi-Fi, audio, SD, USB,
      power) with per-item status: supported / needs work / unknown.

### Phase 3 — build environment and image artifact (software)

- [ ] Stand up the isolated build environment per
      [`build_plan.md`](build_plan.md) (container/VM or restricted
      workspace; ARMv7 toolchain; pinned sources).
- [ ] Build U-Boot + kernel + minimal rootfs (Alpine-based plan) for the
      audited board configuration.
- [ ] Assemble a microSD image **artifact** (file only) with
      [`image_manifest.py`](image_manifest.py) manifest: component
      hashes, image checksum, build provenance.
- [ ] Verify the artifact: reproducible rebuild produces the same
      checksum; ELF/architecture checks confirm ARMv7 binaries.
- [ ] **Stop here.** The artifact + written boot-test instructions are
      the Phase A deliverable. Writing the image to a physical card is a
      manual operator action; booting it is Phase 4.

### Phase 4 — physical boot test (physical; future, gated)

Only after Phases 0–3 evidence is reviewed by the operator:

- [ ] Operator writes the image to a microSD card (manual step, outside
      CETI tooling in Phase A), verifying card identity by size/model.
- [ ] Boot the tablet from microSD with the original Android untouched;
      capture serial/console output if available.
- [ ] Test matrix: display, touch, Wi-Fi, audio, SD, USB, power/thermal.
- [ ] Record results as evidence in the job; failures loop back to
      Phase 2/3 with the failure evidence attached.
- [ ] Confirm stock Android still boots normally with the card removed.

## Safety gates (standing)

- **Never** overwrite NAND/flash, and never write to a physical disk or
  SD card from CETI tooling in Phase A. These capabilities are not
  implemented; see [`../../docs/SECURITY.md`](../../docs/SECURITY.md).
- Audit commands are fixed-argv and read-only. Any new audit command
  must be added to the fixed list in code review, with a test proving
  the argv — never constructed from free-form input.
- Device serials are validated and passed as a single argv element;
  shell metacharacters in a serial are rejected, never escaped-and-run.
- Hypotheses stay labelled as hypotheses until audit evidence confirms
  them. Research notes cite sources; unverified items say so.
- Cloud providers receive tablet identifiers/output only if the operator
  explicitly allows host diagnostics for that provider. Default: local.

## Files in this directory

| File | Purpose |
|---|---|
| `README.md` | This mission plan and safety gates |
| `adb_audit.py` | Read-only ADB audit (dry-run by default; `--execute` for real ADB) |
| `tests/test_adb_audit.py` | Mocked-subprocess tests for the audit script |
| `sunxi_research.md` | Linux-sunxi / U-Boot compatibility research plan + source checklist |
| `build_plan.md` | Isolated cross-compilation + reproducible image plan |
| `image_manifest.py` | Generates an image manifest/checklist only — writes no disks |
| `tests/test_image_manifest.py` | Tests for the manifest generator |

## Physical tests still required (explicit list)

Nothing below has been done. Each requires the actual tablet and the
operator:

1. USB-debugging authorization and a real `adb_audit.py --execute` run.
2. Confirmation of SoC, board ID, DRAM, and partition layout from live
   device output (replacing the hypotheses above).
3. LCD panel, touch controller, Wi-Fi chip, and audio codec
   identification (may need dmesg/driver probing beyond the Phase A
   audit command set — any addition goes through the fixed-argv review).
4. FEL/recovery-mode verification on the physical board.
5. microSD boot test of the built image, with console capture.
6. Peripheral test matrix on hardware (display/touch/Wi-Fi/audio/SD/USB).
7. Stock-Android-still-boots confirmation after all testing.

## How to run the groundwork tests

```sh
python -m unittest discover -s engineering/tablet/tests -v
python engineering/tablet/adb_audit.py            # dry-run fixture report
python engineering/tablet/image_manifest.py --help
```

The dry-run audit writes a fixture-based `HARDWARE.md` + JSON evidence
pair into the chosen output directory and clearly labels every value as
fixture data. It contacts no device.
