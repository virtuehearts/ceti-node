#!/usr/bin/env python3
"""Read-only ADB audit for the Hipstreet Titan mission.

Safety contract (enforced by tests in tests/test_adb_audit.py):

  * Fixed argv only. Every command is a hard-coded argument list; the
    only operator-supplied value that ever enters an argv is a validated
    device serial in the ``-s`` position.
  * No shell is ever used to run a command.
  * Read-only on the device: this script contains no device-write
    command of any kind, and writes files only to the local output
    directory chosen by the operator.
  * Dry-run by default. Without ``--execute`` the script runs NO
    external command at all; it generates a clearly labelled fixture
    report so the report format can be reviewed safely.
  * With ``--execute`` it runs ``adb devices -l`` and, only when an
    explicit ``--serial`` is given, the fixed read-only device commands:
    getprop ro.build.display.id, cat /proc/cpuinfo, cat /proc/meminfo,
    cat /proc/partitions, uname -a, cat /proc/mounts.
  * Subprocesses get a scrubbed environment (allowlist), a timeout, and
    capped output. Provider keys and other operator secrets are never
    passed to a subprocess.

Outputs (local files only):
  HARDWARE.md          human-readable audit report
  audit-evidence.json  machine-readable evidence with provenance

Usage:
  python adb_audit.py                          # dry-run fixture report
  python adb_audit.py --execute                # adb devices -l only
  python adb_audit.py --execute --serial SERIAL
  python adb_audit.py --execute --serial SERIAL --host-gpu
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

SCRIPT_VERSION = "1.0.0"
MAX_OUTPUT_CHARS = 65536
DEFAULT_TIMEOUT = 15
MAX_TIMEOUT = 120

# A serial is a single argv element. Allow the characters real adb
# serials use (alphanumerics, dot, underscore, colon for host:port,
# hyphen) but never a leading hyphen (option injection), whitespace,
# or any shell metacharacter.
SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}$")
ADB_NAME_RE = re.compile(r"^[A-Za-z0-9._/\-:\\]+$")

# Environment variables a subprocess may inherit. Everything else —
# including any provider API keys — is scrubbed.
ENV_ALLOWLIST = ("PATH", "HOME", "SystemRoot", "WINDIR", "TEMP", "TMP",
                 "LANG", "LC_ALL")

# Fixed device commands: (evidence name, device-side argv after "shell").
# This tuple is the complete list. Adding a command means editing this
# tuple in code review and updating the tests that pin it.
DEVICE_COMMANDS = (
    ("build_display_id", ("getprop", "ro.build.display.id")),
    ("cpuinfo", ("cat", "/proc/cpuinfo")),
    ("meminfo", ("cat", "/proc/meminfo")),
    ("partitions", ("cat", "/proc/partitions")),
    ("uname", ("uname", "-a")),
    ("mounts", ("cat", "/proc/mounts")),
)

HOST_GPU_ARGV = ("nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                 "--format=csv,noheader")

# Mission hypotheses (operator-supplied starting points). The audit
# reports evidence for or against each; it never upgrades a hypothesis
# to a fact on weak evidence.
HYPOTHESES = (
    ("SoC is Allwinner A13 (ARMv7)", "soc_a13"),
    ("Board family is INet 86VS", "board_86vs"),
    ("RAM is 512 MB", "ram_512mb"),
    ("Storage is 4 GB NAND", "storage_4gb"),
)

# Questions this audit's command set cannot answer. Always reported.
ALWAYS_UNRESOLVED = (
    "Exact SoC stepping and board revision (needs board-level "
    "identification beyond /proc/cpuinfo).",
    "DRAM size confirmation at the controller level and DRAM timing "
    "parameters for the bootloader.",
    "LCD panel model, resolution, and interface (RGB/LVDS/MIPI) plus "
    "backlight control.",
    "Touch controller model and bus (I2C address, interrupt/reset pins).",
    "Wi-Fi/Bluetooth chip model and firmware requirements.",
    "Audio codec model and routing.",
    "SD/microSD slot wiring and boot-from-SD support in the stock "
    "bootloader.",
    "FEL mode entry method and whether recovery via FEL works on this "
    "board.",
    "Power management (PMIC/AXP model) and battery/charging behavior "
    "under a mainline kernel.",
)


def validate_serial(serial):
    """Return the serial if valid; raise ValueError otherwise."""
    if not isinstance(serial, str) or not SERIAL_RE.match(serial):
        raise ValueError(
            "invalid serial %r: must match %s" % (serial, SERIAL_RE.pattern))
    return serial


def validate_adb_name(name):
    if not isinstance(name, str) or not ADB_NAME_RE.match(name):
        raise ValueError("invalid adb executable name %r" % (name,))
    return name


def scrubbed_env(base_env=None):
    """Build a subprocess environment from the allowlist only."""
    source = os.environ if base_env is None else base_env
    return {key: source[key] for key in ENV_ALLOWLIST if key in source}


def build_devices_argv(adb="adb"):
    return [adb, "devices", "-l"]


def build_device_argv(serial, device_argv, adb="adb"):
    """Fixed argv for one read-only device command."""
    validate_serial(serial)
    return [adb, "-s", serial, "shell"] + list(device_argv)


def all_device_argvs(serial, adb="adb"):
    """Every device argv this script can ever run, in order."""
    return [(name, build_device_argv(serial, argv, adb=adb))
            for name, argv in DEVICE_COMMANDS]


def run_fixed(argv, timeout=DEFAULT_TIMEOUT, runner=None):
    """Run one fixed argv. Never uses a shell. Returns an evidence dict."""
    run = subprocess.run if runner is None else runner
    timeout = max(1, min(int(timeout), MAX_TIMEOUT))
    started = time.monotonic()
    result = {
        "argv": list(argv),
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "error": None,
        "duration_seconds": None,
        "stdout_sha256": None,
        "truncated": False,
    }
    try:
        completed = run(
            list(argv),
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=scrubbed_env(),
        )
        result["returncode"] = completed.returncode
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    except FileNotFoundError:
        result["error"] = "executable not found: %s" % argv[0]
        stdout = ""
        stderr = ""
    except subprocess.TimeoutExpired:
        result["error"] = "timed out after %ds" % timeout
        stdout = ""
        stderr = ""
    if len(stdout) > MAX_OUTPUT_CHARS:
        stdout = stdout[:MAX_OUTPUT_CHARS]
        result["truncated"] = True
    if len(stderr) > MAX_OUTPUT_CHARS:
        stderr = stderr[:MAX_OUTPUT_CHARS]
        result["truncated"] = True
    result["stdout"] = stdout
    result["stderr"] = stderr
    result["stdout_sha256"] = hashlib.sha256(
        stdout.encode("utf-8", "replace")).hexdigest()
    result["duration_seconds"] = round(time.monotonic() - started, 3)
    return result


def fixture_results(serial):
    """Synthetic evidence for dry-run mode. Clearly labelled fixture data."""
    shown_serial = serial or "FIXTURE-SERIAL"
    samples = {
        "devices": (
            "List of devices attached\n"
            "%s\tdevice product:FIXTURE model:FIXTURE_TABLET "
            "device:FIXTURE\n" % shown_serial),
        "build_display_id": "FIXTURE_BUILD_ID_EXAMPLE\n",
        "cpuinfo": (
            "Processor\t: ARMv7 Processor rev 2 (v7l)\n"
            "model name\t: ARMv7 Processor rev 2 (v7l)\n"
            "Hardware\t: sun5i\n"
            "Revision\t: 0000\n"
            "Serial\t\t: 0000000000000000\n"),
        "meminfo": "MemTotal:         510000 kB\nMemFree:          200000 kB\n",
        "partitions": (
            "major minor  #blocks  name\n\n"
            "  93        0    3907584 nand\n"
            "  93        1      16384 nanda\n"),
        "uname": "Linux localhost 3.0.8+ FIXTURE armv7l GNU/Linux\n",
        "mounts": (
            "/dev/block/nandd /system ext4 ro 0 0\n"
            "/dev/block/nande /data ext4 rw 0 0\n"),
    }
    results = {}
    devices_argv = build_devices_argv()
    results["devices"] = _fixture_entry(devices_argv, samples["devices"])
    if serial:
        for name, argv in all_device_argvs(serial):
            results[name] = _fixture_entry(argv, samples[name])
    return results


def _fixture_entry(argv, stdout):
    return {
        "argv": list(argv),
        "returncode": 0,
        "stdout": stdout,
        "stderr": "",
        "error": None,
        "duration_seconds": 0.0,
        "stdout_sha256": hashlib.sha256(
            stdout.encode("utf-8", "replace")).hexdigest(),
        "truncated": False,
        "fixture": True,
    }


def parse_evidence(results):
    """Extract structured facts from raw command evidence."""
    parsed = {}

    build = results.get("build_display_id", {}).get("stdout", "").strip()
    if build:
        parsed["build_display_id"] = build.splitlines()[0].strip()

    cpuinfo = results.get("cpuinfo", {}).get("stdout", "")
    cpu = {}
    for line in cpuinfo.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            cpu[key.strip()] = value.strip()
    if cpu:
        parsed["cpuinfo"] = {
            "hardware": cpu.get("Hardware"),
            "model_name": cpu.get("model name") or cpu.get("Processor"),
            "revision": cpu.get("Revision"),
        }

    meminfo = results.get("meminfo", {}).get("stdout", "")
    match = re.search(r"MemTotal:\s+(\d+)\s*kB", meminfo)
    if match:
        parsed["mem_total_kb"] = int(match.group(1))
        parsed["mem_total_mb"] = round(int(match.group(1)) / 1024, 1)

    partitions = results.get("partitions", {}).get("stdout", "")
    parts = []
    for line in partitions.splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[0].isdigit():
            parts.append({"major": int(fields[0]), "minor": int(fields[1]),
                          "blocks_1k": int(fields[2]), "name": fields[3]})
    if parts:
        parsed["partitions"] = parts

    uname = results.get("uname", {}).get("stdout", "").strip()
    if uname:
        parsed["uname"] = uname.splitlines()[0].strip()

    mounts = results.get("mounts", {}).get("stdout", "")
    mount_lines = [ln for ln in mounts.splitlines() if ln.strip()]
    if mount_lines:
        parsed["mount_count"] = len(mount_lines)
        parsed["mounts"] = mount_lines

    devices = results.get("devices", {}).get("stdout", "")
    attached = []
    for line in devices.splitlines():
        if "\t" in line and not line.startswith("List of devices"):
            attached.append(line.strip())
    if attached:
        parsed["attached_devices"] = attached

    return parsed


def assess_hypotheses(parsed):
    """Score each mission hypothesis against parsed evidence, conservatively."""
    assessments = []
    hardware = (parsed.get("cpuinfo") or {}).get("hardware") or ""
    build = parsed.get("build_display_id") or ""
    mem_mb = parsed.get("mem_total_mb")
    partitions = parsed.get("partitions") or []
    largest_gb = None
    if partitions:
        largest_gb = round(
            max(p["blocks_1k"] for p in partitions) / (1024 * 1024), 2)

    for claim, key in HYPOTHESES:
        if key == "soc_a13":
            if "sun5i" in hardware.lower():
                status = "consistent, not confirmed"
                basis = ("cpuinfo Hardware=%r is the sun5i family string "
                         "(A10/A13 class); exact SoC still needs "
                         "board-level confirmation" % hardware)
            elif hardware:
                status = "not supported by this evidence"
                basis = "cpuinfo Hardware=%r" % hardware
            else:
                status = "unresolved"
                basis = "no cpuinfo Hardware field in evidence"
        elif key == "board_86vs":
            if "86VS" in build:
                status = "consistent, not confirmed"
                basis = ("build id %r contains 86VS; build strings can be "
                         "shared across board revisions" % build)
            elif build:
                status = "not supported by this evidence"
                basis = "build id %r" % build
            else:
                status = "unresolved"
                basis = "no build id in evidence"
        elif key == "ram_512mb":
            if mem_mb is not None and 384 <= mem_mb <= 640:
                status = "consistent, not confirmed"
                basis = ("MemTotal %.1f MB is in the 512 MB class "
                         "(kernel-reserved memory makes the exact figure "
                         "smaller than physical RAM)" % mem_mb)
            elif mem_mb is not None:
                status = "not supported by this evidence"
                basis = "MemTotal %.1f MB" % mem_mb
            else:
                status = "unresolved"
                basis = "no MemTotal in evidence"
        elif key == "storage_4gb":
            if largest_gb is not None and 3.0 <= largest_gb <= 4.5:
                status = "consistent, not confirmed"
                basis = ("largest partition device %.2f GiB is in the "
                         "4 GB class" % largest_gb)
            elif largest_gb is not None:
                status = "not supported by this evidence"
                basis = "largest partition device %.2f GiB" % largest_gb
            else:
                status = "unresolved"
                basis = "no partition data in evidence"
        else:  # pragma: no cover - HYPOTHESES is fixed above
            status, basis = "unresolved", "no assessment rule"
        assessments.append({"claim": claim, "status": status, "basis": basis})
    return assessments


def build_evidence(results, parsed, mode, serial, host_gpu=None):
    """Assemble the JSON evidence document."""
    commands = []
    for name in ("devices",) + tuple(n for n, _ in DEVICE_COMMANDS):
        if name in results:
            entry = dict(results[name])
            entry["name"] = name
            commands.append(entry)
    unresolved = list(ALWAYS_UNRESOLVED)
    if mode != "execute":
        unresolved.insert(
            0, "This report is dry-run fixture data. Every value must be "
               "re-measured on the physical tablet with --execute.")
    if not serial:
        unresolved.insert(
            0, "No --serial was given, so no device commands ran. "
               "Re-run with the tablet's serial from `adb devices -l`.")
    return {
        "schema_version": 1,
        "script": "adb_audit.py",
        "script_version": SCRIPT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "serial": serial,
        "safety": {
            "device_writes": False,
            "shell_used": False,
            "fixed_argv_only": True,
            "environment": "allowlist-scrubbed",
        },
        "commands": commands,
        "parsed": parsed,
        "hypotheses": assess_hypotheses(parsed),
        "unresolved_questions": unresolved,
        "host_gpu": host_gpu,
    }


def render_markdown(evidence):
    lines = []
    lines.append("# Hipstreet Titan — hardware audit")
    lines.append("")
    lines.append("- Generated: %s" % evidence["generated_at"])
    lines.append("- Mode: **%s**" % evidence["mode"])
    lines.append("- Serial: %s" % (evidence["serial"] or "(none given)"))
    lines.append("- Script: adb_audit.py v%s" % evidence["script_version"])
    lines.append("")
    if evidence["mode"] != "execute":
        lines.append("> **DRY-RUN FIXTURE REPORT.** No device was contacted. "
                     "Every value below is synthetic fixture data for "
                     "reviewing the report format. Re-run with `--execute "
                     "--serial <serial>` on the physical tablet for real "
                     "evidence.")
        lines.append("")
    lines.append("Safety: this audit is read-only. It ran fixed-argv "
                 "commands only, used no shell, and wrote nothing to the "
                 "device. The original Android installation is untouched.")
    lines.append("")

    parsed = evidence["parsed"]
    lines.append("## Parsed summary")
    lines.append("")
    if parsed.get("build_display_id"):
        lines.append("- Build display id: `%s`" % parsed["build_display_id"])
    cpu = parsed.get("cpuinfo") or {}
    if cpu:
        lines.append("- CPU hardware: `%s`" % (cpu.get("hardware") or "?"))
        lines.append("- CPU model: `%s`" % (cpu.get("model_name") or "?"))
    if parsed.get("mem_total_mb") is not None:
        lines.append("- MemTotal: %.1f MB (%d kB)"
                     % (parsed["mem_total_mb"], parsed["mem_total_kb"]))
    if parsed.get("uname"):
        lines.append("- Uname: `%s`" % parsed["uname"])
    if parsed.get("attached_devices"):
        lines.append("- Attached devices (adb):")
        for entry in parsed["attached_devices"]:
            lines.append("  - `%s`" % entry)
    if parsed.get("partitions"):
        lines.append("")
        lines.append("| major | minor | blocks (1K) | name |")
        lines.append("|---|---|---|---|")
        for part in parsed["partitions"]:
            lines.append("| %d | %d | %d | %s |"
                         % (part["major"], part["minor"],
                            part["blocks_1k"], part["name"]))
    if not parsed:
        lines.append("- No parsed facts (no device evidence collected).")
    lines.append("")

    lines.append("## Hypotheses vs. evidence")
    lines.append("")
    lines.append("| Hypothesis | Status | Basis |")
    lines.append("|---|---|---|")
    for item in evidence["hypotheses"]:
        lines.append("| %s | %s | %s |"
                     % (item["claim"], item["status"], item["basis"]))
    lines.append("")
    lines.append("Statuses are conservative by design: \"consistent\" is "
                 "not \"confirmed\". Board-level identification still "
                 "requires the research steps in sunxi_research.md.")
    lines.append("")

    lines.append("## Command evidence")
    lines.append("")
    lines.append("| Command | argv | exit | stdout sha256 |")
    lines.append("|---|---|---|---|")
    for command in evidence["commands"]:
        argv_text = " ".join(command["argv"])
        exit_text = ("error: %s" % command["error"]) if command["error"] \
            else str(command["returncode"])
        lines.append("| %s | `%s` | %s | `%s` |"
                     % (command["name"], argv_text, exit_text,
                        (command["stdout_sha256"] or "")[:16]))
    lines.append("")
    lines.append("Full stdout/stderr for every command is in "
                 "`audit-evidence.json` next to this file.")
    lines.append("")

    if evidence.get("host_gpu"):
        gpu = evidence["host_gpu"]
        lines.append("## Host GPU (local build machine)")
        lines.append("")
        if gpu.get("error"):
            lines.append("- nvidia-smi: %s" % gpu["error"])
        else:
            lines.append("- nvidia-smi: `%s`"
                         % (gpu.get("stdout", "").strip() or "(no output)"))
        lines.append("")

    lines.append("## Unresolved questions")
    lines.append("")
    for question in evidence["unresolved_questions"]:
        lines.append("- %s" % question)
    lines.append("")
    lines.append("## Next steps")
    lines.append("")
    lines.append("1. Resolve the questions above via sunxi_research.md "
                 "(cited sources, unverified items marked).")
    lines.append("2. Build the image artifact per build_plan.md; stop at "
                 "the checksummed artifact + instructions.")
    lines.append("3. Physical boot testing only after the safety gates "
                 "in README.md pass, with the operator present.")
    lines.append("")
    return "\n".join(lines)


def write_outputs(out_dir, evidence):
    """Write HARDWARE.md + audit-evidence.json atomically into out_dir."""
    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, "HARDWARE.md")
    json_path = os.path.join(out_dir, "audit-evidence.json")
    _atomic_write(md_path, render_markdown(evidence))
    _atomic_write(json_path, json.dumps(evidence, indent=2, sort_keys=True))
    return md_path, json_path


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def collect(execute, serial, adb="adb", timeout=DEFAULT_TIMEOUT,
            host_gpu=False, runner=None):
    """Collect evidence in dry-run (fixture) or execute mode."""
    if not execute:
        results = fixture_results(serial)
        gpu = None
        if host_gpu:
            gpu = _fixture_entry(list(HOST_GPU_ARGV),
                                 "FIXTURE GPU, 12288 MiB, FIXTURE\n")
        return results, gpu

    results = {"devices": run_fixed(build_devices_argv(adb),
                                    timeout=timeout, runner=runner)}
    if serial:
        for name, argv in all_device_argvs(serial, adb=adb):
            results[name] = run_fixed(argv, timeout=timeout, runner=runner)
    gpu = None
    if host_gpu:
        gpu = run_fixed(list(HOST_GPU_ARGV), timeout=timeout, runner=runner)
    return results, gpu


def main(argv=None, runner=None):
    parser = argparse.ArgumentParser(
        description="Read-only ADB audit (dry-run by default).")
    parser.add_argument("--execute", action="store_true",
                        help="actually run adb (default: fixture dry-run)")
    parser.add_argument("--serial",
                        help="device serial from `adb devices -l` "
                             "(required for device commands)")
    parser.add_argument("--out-dir", default="audit-output",
                        help="local directory for HARDWARE.md + JSON "
                             "(default: audit-output)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help="per-command timeout seconds (max %d)"
                             % MAX_TIMEOUT)
    parser.add_argument("--host-gpu", action="store_true",
                        help="also record host GPU via fixed nvidia-smi "
                             "argv (local build machine check)")
    parser.add_argument("--adb", default="adb",
                        help="adb executable name/path (default: adb)")
    args = parser.parse_args(argv)

    try:
        adb = validate_adb_name(args.adb)
        serial = validate_serial(args.serial) if args.serial else None
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    mode = "execute" if args.execute else "dry-run-fixture"
    results, gpu = collect(args.execute, serial, adb=adb,
                           timeout=args.timeout, host_gpu=args.host_gpu,
                           runner=runner)
    parsed = parse_evidence(results)
    evidence = build_evidence(results, parsed, mode, serial, host_gpu=gpu)
    md_path, json_path = write_outputs(args.out_dir, evidence)
    print("mode: %s" % mode)
    print("wrote: %s" % md_path)
    print("wrote: %s" % json_path)
    if args.execute and results["devices"]["error"]:
        print("warning: %s" % results["devices"]["error"], file=sys.stderr)
        return 3
    if args.execute and not serial:
        print("note: no --serial given; device commands were not run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
