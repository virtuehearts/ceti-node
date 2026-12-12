# Hipstreet Titan — Linux-sunxi / U-Boot compatibility research plan

Status: **research plan, not research results.** This document defines
what must be verified, from which sources, before any board-support
claim is made for the Hipstreet Titan HS-7DTB4A-4GB. A small number of
general sunxi facts were source-checked on 2026-12-12 (cited below);
everything specific to this tablet remains **unverified** until the
physical audit ([`adb_audit.py`](adb_audit.py)) and the checklist below
are completed.

Rule for this file: **no board support is asserted without evidence.**
"Consistent with" is not "supported". A different board's success story
is a lead, not proof.

## Starting hypotheses (from the operator, unconfirmed)

- SoC: Allwinner A13, ARMv7 — suggested by build
  `A13_86VS_M758C1_1309275.20131011`, Android 4.2.2, kernel 3.0.8+.
- Board family: INet 86VS — suggested by the `86VS` build token.
- RAM 512 MB, storage 4 GB — suggested by the model name HS-7DTB4A-4GB.

Each hypothesis must be confirmed or refuted by audit evidence before
research conclusions are drawn from it. If the audit refutes the A13
hypothesis, this plan's sunxi-specific sections are re-scoped, not
forced.

## What the audit must verify (inputs to research)

| # | Fact needed | Audit source | Why it matters |
|---|---|---|---|
| 1 | SoC family string (e.g. `Hardware` in cpuinfo) | `/proc/cpuinfo` | Selects the sunxi family (sun5i vs. other) and kernel/U-Boot code paths |
| 2 | Build display id | `getprop ro.build.display.id` | Cross-checks the operator-supplied build string on the actual unit |
| 3 | Total RAM | `/proc/meminfo` MemTotal | DRAM size class for U-Boot SPL DRAM configuration |
| 4 | Partition layout and device names | `/proc/partitions`, `/proc/mounts` | Confirms NAND layout; proves what must **not** be touched |
| 5 | Kernel version/architecture string | `uname -a` | Confirms ARMv7 userspace/kernel assumptions |
| 6 | Device presence + serial | `adb devices -l` | Binds all evidence to one physical unit |

Known limits of the Phase A audit command set — these need additional
evidence gathered later (any new device command goes through the
fixed-argv code-review process in [`README.md`](README.md), or is
gathered from research sources / physical inspection):

- Exact board ID/revision (silkscreen, `script.bin`/fex contents, or
  bootloader environment — none read by the Phase A audit).
- DRAM chip type/timing (needed for U-Boot DRAM parameters; may require
  reading the stock `script.bin` or the DRAM chip markings).
- LCD panel model/resolution/interface, touch controller, Wi-Fi chip,
  audio codec, PMIC model.
- Whether the stock bootloader boots from microSD, and FEL entry method
  on this board.

## Source-checked general facts (2026-12-12)

Checked via web search snippets on 2026-12-12. These are general sunxi
facts, **not** Hipstreet-specific evidence. Full pages must be read
during the research phase before build decisions rely on them.

1. **A13 is a sun5i SoC in mainline kernel terms.** The kernel's
   Allwinner SoC documentation lists "Allwinner A13 / R8 (sun5i)" among
   mainline-supported SoCs and links A13 datasheet/user-manual PDFs.
   Source: https://www.kernel.org/doc/html/v5.3/arm/sunxi.html
   (v5.3 docs snapshot; re-check against the kernel version actually
   built.)
2. **U-Boot's sunxi port builds one integrated image,
   `u-boot-sunxi-with-spl.bin`, usable from SD/eMMC/SPI and via FEL.**
   Allwinner BootROMs look for a boot image at sector 16 (8 KB) of an
   SD card on the first MMC controller; if no valid boot location is
   found, the BROM enters FEL mode and accepts USB commands that can
   bootstrap the board. A "magic binary" on SD can force FEL entry.
   Source (U-Boot sunxi board documentation patch):
   https://www.mail-archive.com/u-boot@lists.denx.de/msg427233.html
3. **Mainline U-Boot + kernel have booted an A13 board from SD in
   practice** — on an Olimex A13-OLinuXino (a different, well-documented
   board), with LCD configuration being the fiddly part (U-Boot LCD
   settings plus a device-tree display binding fix).
   Source: https://www.olimex.com/forum/index.php?action=printpage;topic=6038.0
   This proves the A13/sun5i mainline path exists; it proves nothing
   about the Hipstreet board's wiring.
4. **A13 tablets have been FEL-accessed by community members** — one
   documented example (a different A13 tablet, board TW_A0910) used
   volume+power to enter FEL, saw USB ID `1f3a:efe8`, and identified
   the SoC via `sunxi-fel ver`. The same page notes A13 is mainlined in
   U-Boot but running fully from NAND needs extra patches — one more
   reason this mission boots from microSD and never touches NAND.
   Source: https://noisebridge.eu/wiki/A13_tablet
   The FEL key combination and touch controller (gslx680 on that unit)
   are **that board's** facts. Whether the Hipstreet uses the same
   combination or controller is unverified.
5. **sunxi-tools provides the FEL host tooling** (`sunxi-fel`) and small
   boot helpers (FEL-to-SPL thunk, FEL SD-boot image, UART hello-world
   SoC identifier). Boot sequence: BROM → FEL or SPL → U-Boot.
   Source (secondary summary; verify against the sunxi-tools repo
   during research): https://deepwiki.com/linux-sunxi/sunxi-tools/6-bootloaders
6. **Historical context (2014):** the linux-sunxi community's U-Boot was
   already SD-card focused, and SD/FEL recovery was a headline property
   of Allwinner devices. Old, but consistent with fact 2.
   Source: http://www.cnx-software.com/2014/02/17/allwinner-linux-sunxi-community-presentation-and-status-report-fosdem-2014

## Source checklist (to complete during research phase)

For each source: record URL, date read, version/commit where relevant,
the exact claim relied on, and whether it was verified against audit
evidence. Status starts as **not yet read in full** for all rows.

- [ ] Linux-sunxi wiki: A13 page, sun5i family pages, board pages for
      86VS/INet-family tablets if any exist, "Linux mainlining effort"
      status for sun5i peripherals.
- [ ] Linux-sunxi wiki: FEL/USBBoot, BROM, boot process, and any
      tablet-specific FEL entry notes.
- [ ] U-Boot documentation (pinned version): sunxi board docs, DRAM
      configuration for sun5i, `u-boot-sunxi-with-spl.bin` SD layout,
      FEL booting, defconfigs for A13 boards (`A13-OLinuXino` and any
      tablet defconfigs).
- [ ] U-Boot source (pinned commit): `board/sunxi/` DRAM files for A13
      boards, LCD/video configuration options, sun5i device trees
      (`sun5i-a13-*.dts`) as reference for a Hipstreet device tree.
- [ ] Mainline kernel (pinned version): `arch/arm/mach-sunxi`, sun5i
      device trees, display (sun4i-drm / panel-simple) bindings, touch
      drivers (incl. gslx680-class controllers), Wi-Fi drivers for
      candidate chips, AXP PMIC support.
- [ ] A13 datasheet + user manual (linked from kernel.org sunxi doc):
      boot sequence, FEL, DRAM controller, LCD controller limits.
- [ ] sunxi-tools (pinned commit): `sunxi-fel` usage, fex tooling for
      reading a stock `script.bin` **if** one is later obtained by an
      approved read-only method.
- [ ] Community reports on INet 86VS / M758-class tablets specifically:
      treat every claim as unverified until matched against audit
      evidence from our unit. Record reporter, date, board revision.
- [ ] Alpine Linux ARMv7 (armhf) documentation for the rootfs plan in
      [`build_plan.md`](build_plan.md): supported architectures, kernel
      requirements (what Alpine expects from a vendor/mainline kernel).

## Compatibility decision tree

After the audit + checklist, exactly one verdict is recorded, with its
evidence:

1. **Existing support:** a U-Boot defconfig + kernel device tree already
   match the audited board (same SoC, DRAM, LCD, touch, PMIC). Evidence
   required: source references **and** audit fields matching each item.
   (Expected to be unlikely for a 2013 budget tablet; do not assume.)
2. **Close variant:** sun5i/A13 mainline support exists and the board
   differs in describable ways (panel timings, touch controller, GPIO
   assignments). Path: new device tree (+ possibly a new U-Boot board
   config with correct DRAM parameters), using an A13 reference board
   (e.g. A13-OLinuXino) as the template. Each differing peripheral gets
   its own evidence line in the matrix below.
3. **Unsupported / blocked:** a required component has no mainline
   driver and no feasible path (e.g. an undocumented touch controller
   with no driver, or DRAM parameters that cannot be determined).
   Record the blocker precisely; a partial verdict ("boots headless,
   touch unsupported") is a valid, honest outcome.

## Peripheral matrix (template — fill from evidence only)

| Peripheral | Audit/research evidence | Mainline status | Action |
|---|---|---|---|
| SoC | *(pending audit)* | sun5i family in mainline (fact 1) | Confirm family string |
| DRAM | *(pending audit)* | U-Boot sun5i DRAM code exists | Determine chip/timing params |
| LCD panel | unknown | sun4i-drm + panel-simple path exists (fact 3) | Identify panel + timings |
| Touch | unknown | depends on controller | Identify controller + bus |
| Wi-Fi | unknown | depends on chip | Identify chip + firmware |
| Audio | unknown | sun5i audio codec path exists in mainline (to verify) | Identify codec routing |
| microSD | slot present (operator) | sunxi MMC driver in mainline (to verify) | Confirm boot-from-SD on this board |
| USB (OTG/host) | ADB works over USB (operator) | sunxi USB drivers in mainline (to verify) | Confirm OTG/FEL behavior |
| PMIC / power | unknown | AXP drivers in mainline (to verify model) | Identify PMIC model |
| NAND | layout from audit | **out of scope — never written** | Read-only documentation only |
| FEL recovery | unverified on this board | BROM FEL is generic sunxi (facts 2, 4) | Verify entry method physically |

## FEL and recovery research questions

Recovery must be *understood before it is needed*, and verified on the
physical board before any boot test:

- What is the FEL entry method on this board (key combination, SD magic
  binary, or boot-failure fallback)? Community example exists for a
  different A13 tablet (fact 4); ours is unverified.
- Does `sunxi-fel ver` identify the SoC as A13 on our unit? (Physical
  test; read-only identification, no writes.)
- Can U-Boot be bootstrapped over FEL to DRAM without writing anything
  persistent? (FEL `uboot` flow per fact 2 — to verify in U-Boot docs.)
- Is there an accessible UART? (The Noisebridge example board had no
  obviously exposed UART; ours unknown. UART access would make boot
  debugging far easier and may require opening the case — operator
  decision, not assumed.)
- Stock recovery: confirm the tablet boots stock Android normally with
  no SD card inserted, before and after every test. This is the primary
  recovery guarantee of the whole mission.

## Open questions (carried until evidence closes them)

1. Is the SoC really an A13, and which stepping? (Audit cpuinfo +
   FEL identification.)
2. What is the exact board ID/revision, and does any community
   documentation cover it? (Silkscreen/fex; may need case opening —
   operator decision.)
3. DRAM: chip part number, size, bus width, timing parameters for
   U-Boot SPL? (Chip markings or stock script.bin via an approved
   read-only path.)
4. LCD: panel model, resolution (7" class suggests 800×480 — a guess,
   not a fact), interface, timings, backlight GPIO?
5. Touch: controller model, I2C address, reset/interrupt GPIOs,
   firmware blob requirements?
6. Wi-Fi: chip model (SDIO/USB), firmware, mainline driver status?
7. Audio: codec path, speaker/headphone routing, mainline support?
8. PMIC: model, battery gauging, charging under mainline?
9. Boot: does the stock BROM/bootloader boot from microSD on this
   board, and at which offset? (Generic sunxi behavior is documented
   in fact 2; this board unverified.)
10. FEL: entry method and `sunxi-fel` identification on this unit?
11. GPU: Mali-400-class on A13 (to verify) — 2D/console first; 3D is
    explicitly not a mission requirement.
12. Thermal/power: sustained-load behavior on a 2013 tablet battery —
    test matrix item, with stock charger only.

## Evidence rules for this research

- Every claim in the completed research notes carries a source (URL +
  date read) or an audit-evidence reference (command + hash from
  `audit-evidence.json`).
- Community/forum claims are leads. They become usable only when
  matched against our unit's audit evidence or a primary source
  (datasheet, U-Boot/kernel source at a pinned commit).
- Contradictions between sources are recorded, not averaged away.
- The verdict (existing / close variant / blocked) is recorded with its
  full evidence chain in the autonomy job, so a restart resumes from
  the verdict instead of re-litigating it.
