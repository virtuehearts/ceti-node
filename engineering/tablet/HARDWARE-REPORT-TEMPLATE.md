# Hipstreet Titan — verified hardware report

Status legend (every row must carry one):

- **CONFIRMED** — value came from live device output; the evidence
  file and command are named.
- **HYPOTHESIS** — operator-supplied or inferred (e.g. from the build
  string); not yet measured on the device.
- **UNRESOLVED** — no evidence yet; the next measurement step is named.

No kernel, device-tree, or bootloader decision may cite a HYPOTHESIS
or UNRESOLVED row. The Linux build plan consumes CONFIRMED rows only.

## Device identity

| Item | Value | Status | Evidence |
|---|---|---|---|
| Model | Hipstreet Titan HS-7DTB4A-4GB | HYPOTHESIS | operator-supplied |
| Android version | 4.2.2 | HYPOTHESIS | operator-supplied |
| Kernel | 3.0.8+ | HYPOTHESIS | operator-supplied |
| Build fingerprint | A13_86VS_M758C1_1309275.20131011 | HYPOTHESIS | operator-supplied |
| ADB serial | — | UNRESOLVED | `adb devices -l` (needs tablet) |

## SoC and board

| Item | Value | Status | Evidence |
|---|---|---|---|
| SoC | Allwinner A13 (suggested by build string) | HYPOTHESIS | build string only |
| Board family | INet 86VS (suggested by build string) | HYPOTHESIS | build string only |
| CPU | — | UNRESOLVED | `/proc/cpuinfo` via audit |
| Board ID (script.bin / fex) | — | UNRESOLVED | audit + research |
| FEL / recovery access | — | UNRESOLVED | physical verification |

## Memory and storage

| Item | Value | Status | Evidence |
|---|---|---|---|
| RAM size | 512 MB (guessed) | HYPOTHESIS | model class only |
| RAM timing (DRAM params) | — | UNRESOLVED | audit; U-Boot needs exact values |
| NAND size | 4 GB (model suffix) | HYPOTHESIS | model suffix only |
| Partition layout | — | UNRESOLVED | `/proc/partitions`, mounts via audit |
| microSD slot | — | UNRESOLVED | physical + audit |

## Peripherals

| Item | Value | Status | Evidence |
|---|---|---|---|
| LCD panel + timing | — | UNRESOLVED | dmesg / driver probe |
| Touch controller | — | UNRESOLVED | dmesg / input devices |
| Wi-Fi chip | — | UNRESOLVED | dmesg / modules |
| Audio codec | — | UNRESOLVED | dmesg / alsa |
| PMIC / power | — | UNRESOLVED | dmesg / research |
| USB (OTG/host) | — | UNRESOLVED | audit + physical |
| Buttons / LEDs | — | UNRESOLVED | physical |

## Software evidence

| Item | Value | Status | Evidence |
|---|---|---|---|
| `adb_audit.py --execute` run | not run | UNRESOLVED | needs tablet + USB debugging |
| `HARDWARE.md` + JSON evidence | fixture only | HYPOTHESIS | dry-run output, labelled fixture |
| Linux-sunxi board match | — | UNRESOLVED | sunxi_research.md checklist |
| U-Boot board support | — | UNRESOLVED | research |
| Kernel sunxi status | — | UNRESOLVED | research |

## Verdict (filled after audit + research)

- Board support verdict: _existing / close-variant (new DT) /
  unsupported_ — with cited sources.
- Peripheral matrix: per-item supported / needs-work / unknown.
- Build decision: proceed to image build only when SoC, board ID,
  DRAM parameters, and LCD timing are CONFIRMED.

## Physical steps awaiting the tablet + per-step authorization

Nothing below is authorized by this template. Each step needs the
operator present and an explicit go-ahead recorded in the mission:

1. Enable USB debugging on the tablet; authorize the host PC.
2. Run `adb_audit.py --execute --serial <serial>` (read-only).
3. Review audit evidence; resolve or carry forward every UNRESOLVED
   row above.
4. Verify FEL/recovery entry on the physical board (no writes).
5. Operator writes the built image to a microSD card manually
   (outside CETI tooling; card identity verified by size/model).
6. Boot from microSD; capture console output if available.
7. Peripheral test matrix on hardware.
8. Confirm stock Android still boots with the card removed.

Explicitly out of scope until separately authorized: NAND writes,
rooting, flashing, bootloader replacement, any physical storage
write from CETI tooling.
