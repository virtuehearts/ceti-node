#!/usr/bin/env python3
"""Image manifest + checklist generator for the Hipstreet Titan build.

This script produces *paperwork about* a built image: a JSON manifest
binding component hashes to the final image hash, and a Markdown
checklist for the gated physical boot test.

Safety contract (enforced by tests in tests/test_image_manifest.py):

  * No disk writes. It never opens a device node, never writes an
    image, and refuses any input or output path under /dev.
  * No subprocesses. Hashing and ELF inspection are pure Python.
  * It writes exactly two local files: image-manifest.json and
    IMAGE-CHECKLIST.md, in the operator-chosen output directory.

Usage:
  python image_manifest.py create --out-dir build-out \
      --board hipstreet-titan-hs-7dtb4a-4gb \
      --image build-out/sdcard.img \
      --rebuild-image build-out/sdcard-rebuild.img \
      --component uboot=build-out/u-boot-sunxi-with-spl.bin \
      --component kernel=build-out/zImage \
      --component dtb=build-out/board.dtb \
      --elf kernel
  python image_manifest.py verify --manifest build-out/image-manifest.json
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

SCRIPT_VERSION = "1.0.0"
CHUNK = 1024 * 1024

EM_ARM = 40
EM_AARCH64 = 183
MACHINE_NAMES = {EM_ARM: "ARM", EM_AARCH64: "AArch64"}


def reject_device_path(path):
    """Refuse paths that name a device node or live under /dev."""
    normalized = os.path.normpath(path)
    if normalized == "/dev" or normalized.startswith("/dev" + os.sep):
        raise ValueError("refusing device path: %s" % path)
    return path


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def file_record(path):
    reject_device_path(path)
    return {
        "path": path,
        "sha256": sha256_file(path),
        "size_bytes": os.path.getsize(path),
    }


def elf_machine(path):
    """Return (e_machine, name) for an ELF file, or (None, reason)."""
    reject_device_path(path)
    with open(path, "rb") as fh:
        header = fh.read(20)
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return None, "not an ELF file"
    ei_data = header[5]
    if ei_data == 1:
        machine = int.from_bytes(header[18:20], "little")
    elif ei_data == 2:
        machine = int.from_bytes(header[18:20], "big")
    else:
        return None, "unknown ELF data encoding %d" % ei_data
    return machine, MACHINE_NAMES.get(machine, "machine-%d" % machine)


def parse_component(spec):
    name, sep, path = spec.partition("=")
    if not sep or not name or not path:
        raise ValueError("component must be NAME=PATH, got %r" % spec)
    return name, reject_device_path(path)


def build_checklist(image, rebuild, components, elf_names):
    checklist = []

    def add(item, status, detail):
        checklist.append({"item": item, "status": status,
                          "detail": detail})

    add("All build components hashed",
        "verified" if components else "pending",
        "%d component(s) recorded" % len(components))
    add("Image artifact hashed",
        "verified" if image else "pending",
        image["sha256"] if image else "no --image given yet")
    if rebuild is None:
        add("Reproducible rebuild matches image", "pending",
            "no --rebuild-image given; rebuild test not yet run")
    elif rebuild["matches"]:
        add("Reproducible rebuild matches image", "verified",
            "rebuild sha256 equals image sha256")
    else:
        add("Reproducible rebuild matches image", "failed",
            "rebuild sha256 differs; every differing byte must be "
            "explained in the manifest or the artifact fails")
    by_name = {c["name"]: c for c in components}
    for name in elf_names:
        component = by_name.get(name)
        if component is None:
            add("ELF architecture (ARM) confirmed: %s" % name, "pending",
                "component not present")
        elif component.get("elf") and \
                component["elf"]["machine"] == EM_ARM:
            add("ELF architecture (ARM) confirmed: %s" % name, "verified",
                "e_machine=ARM (40)")
        elif component.get("elf"):
            add("ELF architecture (ARM) confirmed: %s" % name, "failed",
                "e_machine=%s" % component["elf"]["name"])
        else:
            add("ELF architecture (ARM) confirmed: %s" % name, "pending",
                "ELF header not parsed")
    add("Manifest signed into REGULA receipt", "pending",
        "signing happens when the build is recorded as a verified "
        "autonomy job completion")
    add("Boot-test instructions reviewed by operator", "pending",
        "see build_plan.md boot test plan")
    add("Physical microSD write", "manual-operator-step-not-performed",
        "Phase A tooling never writes cards/disks; the operator writes "
        "the card manually after verifying the image hash")
    add("Physical boot test on tablet", "pending",
        "requires the actual hardware; see README.md physical tests")
    add("Stock Android still boots (card removed)", "pending",
        "mandatory confirmation after any boot test")
    return checklist


def create_manifest(board, image_path, rebuild_path, component_specs,
                    elf_names):
    components = []
    for spec in component_specs:
        name, path = parse_component(spec)
        record = file_record(path)
        record["name"] = name
        if name in elf_names:
            machine, machine_name = elf_machine(path)
            record["elf"] = {"machine": machine, "name": machine_name}
        components.append(record)

    image = file_record(image_path) if image_path else None
    rebuild = None
    if rebuild_path:
        rebuild = file_record(rebuild_path)
        rebuild["matches"] = bool(
            image and rebuild["sha256"] == image["sha256"])

    return {
        "schema_version": 1,
        "script": "image_manifest.py",
        "script_version": SCRIPT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "board": board,
        "safety": {
            "disk_writes": False,
            "device_nodes_opened": False,
            "subprocesses": False,
        },
        "image": image,
        "rebuild": rebuild,
        "components": components,
        "checklist": build_checklist(image, rebuild, components,
                                     elf_names),
    }


def render_checklist(manifest):
    lines = []
    lines.append("# Image manifest checklist — %s" % manifest["board"])
    lines.append("")
    lines.append("- Generated: %s" % manifest["generated_at"])
    lines.append("- Script: image_manifest.py v%s"
                 % manifest["script_version"])
    lines.append("")
    lines.append("This checklist describes a built image **file**. "
                 "Nothing here has been written to a card or device. "
                 "Verify the image SHA-256 against this manifest "
                 "before any manual card write.")
    lines.append("")
    if manifest["image"]:
        lines.append("## Image artifact")
        lines.append("")
        lines.append("- Path: `%s`" % manifest["image"]["path"])
        lines.append("- SHA-256: `%s`" % manifest["image"]["sha256"])
        lines.append("- Size: %d bytes" % manifest["image"]["size_bytes"])
        lines.append("")
    if manifest["components"]:
        lines.append("## Components")
        lines.append("")
        lines.append("| Name | Path | Size | SHA-256 | ELF |")
        lines.append("|---|---|---|---|---|")
        for component in manifest["components"]:
            elf = component.get("elf")
            elf_text = elf["name"] if elf else ""
            lines.append("| %s | `%s` | %d | `%s` | %s |"
                         % (component["name"], component["path"],
                            component["size_bytes"],
                            component["sha256"][:16], elf_text))
        lines.append("")
    lines.append("## Checklist")
    lines.append("")
    lines.append("| Item | Status | Detail |")
    lines.append("|---|---|---|")
    for entry in manifest["checklist"]:
        lines.append("| %s | %s | %s |"
                     % (entry["item"], entry["status"], entry["detail"]))
    lines.append("")
    lines.append("Statuses: `verified` = checked by this script from "
                 "file evidence; `pending` = not yet done; `failed` = "
                 "checked and wrong; "
                 "`manual-operator-step-not-performed` = a physical "
                 "step Phase A tooling deliberately does not perform.")
    lines.append("")
    return "\n".join(lines)


def write_manifest(out_dir, manifest):
    reject_device_path(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, "image-manifest.json")
    md_path = os.path.join(out_dir, "IMAGE-CHECKLIST.md")
    _atomic_write(json_path,
                  json.dumps(manifest, indent=2, sort_keys=True))
    _atomic_write(md_path, render_checklist(manifest))
    return json_path, md_path


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _resolve(path, manifest_dir):
    if os.path.exists(path):
        return path
    candidate = os.path.join(manifest_dir, path)
    return candidate


def verify_manifest(manifest_path):
    """Re-hash every recorded file. Return (ok, problems)."""
    reject_device_path(manifest_path)
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    manifest_dir = os.path.dirname(os.path.abspath(manifest_path))
    problems = []

    records = []
    if manifest.get("image"):
        records.append(("image", manifest["image"]))
    if manifest.get("rebuild"):
        records.append(("rebuild", manifest["rebuild"]))
    for component in manifest.get("components", []):
        records.append((component["name"], component))

    for label, record in records:
        path = _resolve(record["path"], manifest_dir)
        try:
            reject_device_path(path)
        except ValueError as exc:
            problems.append("%s: %s" % (label, exc))
            continue
        if not os.path.exists(path):
            problems.append("%s: missing file %s" % (label, record["path"]))
            continue
        actual = sha256_file(path)
        if actual != record["sha256"]:
            problems.append("%s: sha256 mismatch (manifest %s, actual %s)"
                            % (label, record["sha256"], actual))
        if os.path.getsize(path) != record["size_bytes"]:
            problems.append("%s: size mismatch" % label)
    return (not problems), problems


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate/verify an image manifest (no disk writes).")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="hash components + image, "
                                           "write manifest + checklist")
    create.add_argument("--out-dir", required=True)
    create.add_argument("--board", default="hipstreet-titan-hs-7dtb4a-4gb")
    create.add_argument("--image", help="built image file to hash")
    create.add_argument("--rebuild-image",
                        help="second build's image file, for the "
                             "reproducibility check")
    create.add_argument("--component", action="append", default=[],
                        metavar="NAME=PATH",
                        help="build component file (repeatable)")
    create.add_argument("--elf", action="append", default=[],
                        metavar="NAME",
                        help="component name to ELF-architecture-check "
                             "(repeatable)")

    verify = sub.add_parser("verify", help="re-hash a manifest's files")
    verify.add_argument("--manifest", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            manifest = create_manifest(args.board, args.image,
                                       args.rebuild_image, args.component,
                                       args.elf)
            json_path, md_path = write_manifest(args.out_dir, manifest)
            print("wrote: %s" % json_path)
            print("wrote: %s" % md_path)
            failed = [c for c in manifest["checklist"]
                      if c["status"] == "failed"]
            for entry in failed:
                print("FAILED: %s" % entry["item"], file=sys.stderr)
            return 1 if failed else 0
        ok, problems = verify_manifest(args.manifest)
        if ok:
            print("OK: all recorded hashes verify.")
            return 0
        for problem in problems:
            print("MISMATCH: %s" % problem, file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
