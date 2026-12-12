# Hipstreet Titan — build plan (isolated cross-compilation + image artifact)

Status: **plan only.** No build has been run. This document defines how
the bootable microSD image will be built once the audit
([`adb_audit.py`](adb_audit.py)) and research
([`sunxi_research.md`](sunxi_research.md)) produce a board verdict.

Hard boundary for Phase A: **the build stops at a checksummed image
artifact plus written boot-test instructions.** No script in this
repository writes to a physical SD card or disk. Writing the artifact to
a card is a manual operator action, outside CETI tooling, after the
safety gates in [`README.md`](README.md) pass.

CETI-node — from sovereign AI terminal to sovereign autonomous workstation.

## Mission framing

- Local first: builds run on the operator's machine (RTX 3060 host for
  model work; CPU cross-compilation for the image). Cloud providers are
  used only when necessary and authorized; a kernel build never needs
  one.
- Progress preserved across restarts: every build step records its
  inputs (pinned commits, config hashes), outputs (artifact hashes),
  and logs as job evidence.
- Actual results, not instructions: the deliverable is the artifact and
  its verification evidence.

## Isolated build environment

Cross-compiling a kernel/U-Boot executes build scripts and compilers
from source trees. That code is treated as untrusted until pinned and
reviewed, so builds run isolated:

Preferred: **container** (Docker/Podman) on the operator's Linux host,
or a **dedicated VM**. Minimum properties either way:

- No access to CETI `data/`, node identity keys, provider API keys, or
  the operator's home directory. The build workspace is the only mount.
- Network access only during the pinned-source fetch step, then off for
  the build itself (fetch and build are separate, recorded steps).
- Non-root build user inside the environment; no privileged containers.
- Resource caps: CPU, RAM, disk quota, and a wall-clock timeout per
  build step (enforced by the autonomy executor in Phase A jobs, or by
  the operator when running manually).
- The environment definition (Containerfile/VM spec) is versioned in
  the job workspace so the build is reproducible by construction.

Fallback (only if no container/VM is available): a restricted workspace
directory with a scrubbed environment, an unprivileged OS user, and the
same fetch/build separation. This fallback is weaker and is recorded as
such in the build evidence — it is not presented as equivalent isolation.

## Toolchain

- Target: ARMv7 hard-float (`armhf` / `arm-linux-gnueabihf`) — final
  confirmation from the audit's `uname`/cpuinfo evidence. (A13 is an
  ARMv7 Cortex-A8-class core; see sunxi_research.md fact 1. The
  toolchain choice is still recorded as audit-dependent.)
- Compiler: pinned GCC cross toolchain, either the distribution's
  `gcc-arm-linux-gnueabihf` at a recorded version or a pinned
  Bootlin/ARM release tarball with a recorded SHA-256. One toolchain,
  one version, recorded in the manifest.
- Build tools: `make`, `bc`, `bison`, `flex`, `libssl-dev` (host),
  `device-tree-compiler`, `u-boot-tools` (mkimage), `parted`/`sfdisk`
  and filesystem tools for image assembly (file-based only),
  `sunxi-tools` for FEL identification during physical testing.
- Every tool version is captured into the build manifest
  ([`image_manifest.py`](image_manifest.py)).

## Sources (pinned, fetched separately from building)

| Component | Source | Pinning |
|---|---|---|
| U-Boot | Upstream U-Boot (sunxi port) | Exact release tag or commit; tarball/repo hash recorded |
| Kernel | Mainline Linux (sunxi support) | Exact version/commit; config file hashed |
| Device tree | Written for this board from an A13 reference DT | File hashed; based-on reference recorded |
| Rootfs | Alpine Linux armhf | Exact release; package list + apk hashes recorded |
| sunxi-tools | linux-sunxi/sunxi-tools | Exact commit (host-side FEL tooling only) |

Fetch step rules:

- Fetch over HTTPS from the projects' official locations; verify
  published checksums/signatures where the project provides them.
- Record URL, version, and SHA-256 of everything fetched.
- No fetched code is executed during the fetch step. Execution happens
  only in the isolated build step, after pins are recorded.

## Kernel and rootfs options (decide from research verdict)

Kernel:

- **Mainline kernel with a board device tree** — the preferred path if
  the research verdict is "close variant" (see sunxi_research.md).
  Base config: sunxi multi-platform defconfig (`sunxi_defconfig`
  class), trimmed to the board: sun5i SoC, MMC, USB, display
  (sun4i-drm/panel), touch (per identified controller), Wi-Fi (per
  identified chip), audio, AXP PMIC (per identified model), ext4/vfat,
  serial console.
- **Vendor 3.0.8-era kernel** — rejected as the mission target: it is
  the stock Android kernel's generation, unmaintained, and building a
  modern userspace on it is a dead end. It remains useful only as a
  *reference* (e.g. stock config/fex values) if obtainable read-only.
- Kernel version choice is pinned at build time to a maintained LTS
  whose sun5i support the research checklist has verified. The version
  is a research output, not assumed here.

Rootfs:

- **Alpine Linux armhf, minimal:** BusyBox userland, OpenRC, SSH server
  (key-only), basic networking (Wi-Fi via wpa_supplicant if the chip
  is supported), serial + framebuffer console. Small enough for a
  512 MB-class device; package-managed and reproducible.
- Rootfs is assembled as a directory tree in the build workspace, then
  packed into the image's root partition. No rootfs step touches a
  physical device.
- First-boot behavior: read-only-by-default root with a writable data
  area, or a fully writable root — decided in the image manifest and
  recorded; either way, the tablet's NAND is never mounted writable by
  default (it is not mounted at all unless a later, explicitly approved
  read-only inspection is needed).

## Boot chain (target)

1. Allwinner BROM loads SPL from microSD at the sunxi offset (sector
   16 / 8 KB per U-Boot sunxi documentation — re-verify against the
   pinned U-Boot version; see sunxi_research.md fact 2).
2. U-Boot SPL initializes DRAM with the board's DRAM parameters (the
   single most board-specific input; sourced per sunxi_research.md
   open question 3).
3. U-Boot proper loads kernel + device tree + boot script from the
   boot partition.
4. Kernel boots Alpine rootfs from the root partition; console on
   serial (if UART exists) and framebuffer.

FEL alternative for debugging: bootstrap U-Boot over USB FEL into DRAM
(no persistent writes) to test SPL/DRAM/kernel before ever writing a
card. This is a physical-test step, gated like all hardware steps, and
uses `sunxi-fel` read/identify operations before any execute-into-DRAM
step is approved.

## Reproducible image assembly

Image layout (file artifact only):

- Partition table: MBR (sunxi BROM reads SPL at a fixed offset before
  the first partition; GPT is possible on sunxi but MBR is the simpler,
  well-trodden path for this class of device — final choice recorded
  in the manifest with its rationale).
- SPL+U-Boot (`u-boot-sunxi-with-spl.bin`) written into the image
  **file** at the documented offset, by the assembly step operating on
  the file — never on a device node.
- Boot partition (FAT): kernel `zImage`, board `.dtb`, `boot.scr`
  (compiled from a hashed `boot.cmd`), optional initramfs.
- Root partition (ext4): Alpine rootfs tree.
- Image size: sized to fit a common microSD card with headroom; the
  exact size is a manifest field, chosen at build time.

Reproducibility requirements:

- Fixed timestamps where the tooling allows (`SOURCE_DATE_EPOCH`),
  deterministic filesystem creation options recorded in the manifest.
- **Rebuild test:** two clean builds from the same pins must produce
  the same image SHA-256, or every differing byte must be explained in
  the manifest (e.g. a documented non-deterministic field). Unexplained
  differences fail the artifact.
- Architecture verification: `file`/ELF checks on the kernel, U-Boot,
  and sample rootfs binaries confirm ARMv7; the DTB decompiles
  (`dtc -I dtb -O dts`) and matches the source DTS hash chain.

## Checksum and signing

- SHA-256 of: every fetched source, the toolchain, each build output
  (SPL/U-Boot, kernel, DTB, boot script), the rootfs tree manifest,
  and the final image.
- The image manifest ([`image_manifest.py`](image_manifest.py)) binds
  these together: inputs → outputs → image, with build provenance
  (environment definition hash, tool versions, timestamps, operator/job
  id).
- The manifest is signed with the node's REGULA_CORE identity key when
  the artifact is recorded as a verified job completion (see
  [`../../docs/AUTONOMY.md`](../../docs/AUTONOMY.md) receipts). Until
  then, the manifest's hashes are the integrity mechanism, and the
  artifact is labelled unverified.
- Anyone with the manifest can verify the image byte-for-byte before
  writing it to a card. The boot-test instructions include that
  verification as step one.

## Boot test plan (physical, gated — after artifact verification)

Preconditions: safety gates in README.md all green; recovery understood
(stock Android boots with no card; FEL entry method verified);
operator present; original Android untouched.

1. Operator verifies the image SHA-256 against the signed manifest.
2. Operator writes the image to a microSD card manually (outside CETI
   tooling), confirming the target card by model/size before writing,
   and re-reads/verifies the card contents against the image hash.
3. Insert card, power on. Capture everything observable: display
   output, serial console (if UART), FEL fallback behavior if boot
   fails.
4. Test matrix, each recorded as evidence:
   - U-Boot banner + DRAM size report matches audit.
   - Kernel boots to login (serial and/or framebuffer console).
   - Display: correct resolution/timings, no corruption, backlight.
   - Touch: input events, calibration, multitouch if supported.
   - Wi-Fi: scan, associate, throughput sanity check.
   - Audio: playback path, volume control.
   - microSD rootfs: read/write integrity, clean shutdown.
   - USB: host/OTG behavior as applicable.
   - Power: battery reporting, charging, thermal under load.
   - Stability: 1-hour soak, reboot cycles.
5. Remove card; confirm stock Android boots normally. Record the
   confirmation as evidence. **This step is mandatory, not optional.**
6. Failures loop back to research/build with logs attached; the image
   version increments; no silent in-place fixes on the card.

## Recovery instructions (summary)

- **Normal recovery:** power off, remove the microSD card, power on.
  Stock Android on NAND was never modified, so the tablet returns to
  its original state. This is the mission's primary safety property.
- **If the tablet does not power on normally:** charge with the stock
  charger, retry. Then FEL identification (`sunxi-fel ver` /
  `sunxi-fel --list`) using the entry method verified in research —
  read-only identification first. FEL can bootstrap U-Boot into DRAM
  for diagnosis without writing NAND.
- **Never** use factory flashing tools (LiveSuit/PhoenixSuit class) as
  a recovery shortcut in this mission: they write NAND, which this
  mission forbids. If stock Android ever fails to boot with the card
  removed, stop and reassess with the operator before any further
  step — that outcome would mean a mission safety property was
  violated and must be investigated, not papered over.

## Stop line

Phase A deliverables from this plan:

1. Isolated build environment definition (versioned).
2. Pinned sources + hashes.
3. Board device tree + U-Boot config (from research verdict).
4. Built components with hashes.
5. Reproducible microSD image **file** + signed manifest.
6. Boot-test instructions (this document + manifest).

Explicitly **not** Phase A: writing the image to a card from CETI
tooling, booting it unattended, any NAND access beyond the read-only
audit's partition listing, any firmware flashing. Those require the
physical-test gates and, for tooling writes, the future supervised
workflow described in [`../../docs/SECURITY.md`](../../docs/SECURITY.md).
