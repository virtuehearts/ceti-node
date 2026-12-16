#!/usr/bin/env python3
"""Build the CETI QEMU sandbox guest image (reproducible, pinned).

The guest is an Alpine Linux virt kernel + a custom initramfs:
Alpine's initramfs-virt plus the 9p kernel modules (from the
ISO's modloop), a full working userland (pinned Alpine
packages: C toolchain, lynx/wget/curl, coreutils and the
regular Linux tools an agent needs), and the CETI guest agent
(scripts/qemu-guest/). The host shares the job workspace and a
control directory into the guest over virtio-9p; the guest has
no network unless QEMU is started with one (the guest init
configures eth0 only when a NIC exists).

Hardening applied at build time: /etc/shadow and /etc/gshadow
are stripped (the guest has no login; shadow data must never
be readable in-guest) and setuid/setgid bits are masked off
package files (the guest agent runs as guest root; setuid is
unnecessary attack surface inside the VM boundary).

Pins (verify before trusting a rebuild):
  Alpine virt ISO 3.21.3
    sha256 f28171c35bbf623aa3cbaec4b8b29297f13095b892c1a283b15970f7eb490f2d
  Alpine packages: resolved from the v3.21 main APKINDEX at
    build time; each .apk is verified against the index SHA1
    and recorded (name, version, sha256) in the manifest.

Build requirements: Python 3.10+, pycdlib (pip install pycdlib),
unsquashfs (squashfs-tools; CETI_UNSQUASHFS overrides the path).
On Windows, run this under WSL2 or use a prebuilt guest
directory (see docs/engineering/RTX3060-RUNBOOK.md).

Usage:
  python3 scripts/build_qemu_guest.py [--out DIR] [--keep-downloads]
Default out: <repo>/data/qemu-guest (gitignored runtime data).
"""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ISO_URL = ("https://dl-cdn.alpinelinux.org/alpine/v3.21/releases/"
           "x86_64/alpine-virt-3.21.3-x86_64.iso")
ISO_SHA256 = ("f28171c35bbf623aa3cbaec4b8b29297f13095b892c1a283b1597"
              "0f7eb490f2d")
APK_BASE = "https://dl-cdn.alpinelinux.org/alpine/v3.21/main/x86_64"
# Full working userland: language runtimes, the C toolchain,
# network clients, and the regular Linux tools. The resolver
# pulls the full dependency closure; every .apk is verified
# against the APKINDEX and recorded in the manifest.
GUEST_PACKAGES = [
    # runtimes / version control
    "python3", "python3-dev", "git", "bash",
    # C toolchain
    "gcc", "g++", "make", "cmake", "ninja", "binutils",
    "musl-dev", "linux-headers", "pkgconf",
    # network clients (work only when the job policy gives the
    # guest a NIC; see qemu_sandbox allow_network)
    "lynx", "wget", "curl", "ca-certificates-bundle",
    "iproute2", "iputils", "openssh-client",
    # regular Linux tools
    "coreutils", "util-linux", "grep", "sed", "gawk",
    "tar", "gzip", "xz", "file", "which", "procps-ng",
    "diffutils", "findutils",
]
MODULES = [
    "kernel/fs/netfs/netfs.ko",
    "kernel/net/9p/9pnet.ko",
    "kernel/net/9p/9pnet_virtio.ko",
    "kernel/fs/9p/9p.ko",
]
# virtio-net (network-permitted guests only). Included when the
# modloop ships them as modules; a kernel with virtio-net
# built in needs none. The guest init insmods what exists and
# configures eth0 only when a NIC is present.
NET_MODULE_NAMES = ["virtio_net.ko", "net_failover.ko",
                    "failover.ko"]
# Guest has no login: shadow data must never be readable
# in-guest (keeps the sandbox escape property by construction).
STRIPPED_PATHS = {"etc/shadow", "etc/gshadow"}


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def download(url, dest):
    print("download", url)
    req = urllib.request.Request(url, headers={"User-Agent": "ceti-guest-build"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f, 1024 * 256)


# ---- newc cpio ---------------------------------------------------

def read_cpio(data):
    entries = []  # (name, mode, data, linkname)
    off = 0
    while off + 110 <= len(data):
        if data[off:off + 6] != b"070701":
            break
        fields = [int(data[off + 6 + i * 8:off + 14 + i * 8], 16)
                  for i in range(13)]
        mode, filesize, namesize = fields[1], fields[6], fields[11]
        name = data[off + 110:off + 110 + namesize - 1].decode()
        off += 110 + namesize
        off = (off + 3) & ~3
        body = data[off:off + filesize]
        off += filesize
        off = (off + 3) & ~3
        if name == "TRAILER!!!":
            break
        entries.append((name, mode, body))
    return entries


def write_cpio(entries):
    """Deterministic newc archive: sorted names, uid/gid 0,
    mtime 0, sequential inodes."""
    out = io.BytesIO()
    ino = 1
    for name, mode, body in sorted(entries, key=lambda e: e[0]):
        name_b = name.encode() + b"\0"
        fields = [ino, mode, 0, 0, 1, 0, len(body), 0, 0, 0, 0,
                  len(name_b), 0]
        header = b"070701" + b"".join(b"%08x" % v for v in fields)
        out.write(header)
        out.write(name_b)
        pad = (4 - (110 + len(name_b)) % 4) % 4
        out.write(b"\0" * pad)
        out.write(body)
        out.write(b"\0" * ((4 - len(body) % 4) % 4))
        ino += 1
    name_b = b"TRAILER!!!\0"
    fields = [0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(name_b), 0]
    out.write(b"070701" + b"".join(b"%08x" % v for v in fields))
    out.write(name_b)
    out.write(b"\0" * ((4 - (110 + len(name_b)) % 4) % 4))
    data = out.getvalue()
    # Pad to a 512-byte block boundary (cpio convention; the
    # kernel otherwise warns about junk after the trailer).
    data += b"\0" * ((512 - len(data) % 512) % 512)
    return data


# ---- apk ---------------------------------------------------------

def load_apkindex(work):
    path = os.path.join(work, "APKINDEX.tar.gz")
    download(APK_BASE + "/APKINDEX.tar.gz", path)
    with tarfile.open(path) as tf:
        text = tf.extractfile("APKINDEX").read().decode()
    index = {}
    provides = {}
    for stanza in text.split("\n\n"):
        fields = {}
        for line in stanza.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                fields[k] = v
        name = fields.get("P")
        if not name:
            continue
        index[name] = fields
        for prov in (fields.get("p") or "").split():
            provides.setdefault(prov.split("=")[0], name)
        provides[name] = name
    return index, provides


def resolve_packages(index, provides, wanted):
    resolved = {}
    queue = list(wanted)
    while queue:
        name = queue.pop(0)
        pkg_name = provides.get(name)
        if pkg_name is None:
            raise SystemExit("package not found in APKINDEX: %s" % name)
        if pkg_name in resolved:
            continue
        fields = index[pkg_name]
        resolved[pkg_name] = fields
        for dep in (fields.get("D") or "").split():
            dep = dep.lstrip("!").split("=")[0].split("<")[0].split(">")[0]
            if dep and dep not in resolved:
                queue.append(dep)
    return resolved


def fetch_apk(fields, work):
    filename = "%s-%s.apk" % (fields["P"], fields["V"])
    path = os.path.join(work, filename)
    if not os.path.exists(path):
        download(APK_BASE + "/" + filename, path)
    data = open(path, "rb").read()
    expected = (fields.get("C") or "")
    if expected.startswith("Q1"):
        # APKINDEX C: is the SHA1 of the .apk's compressed control
        # stream (the second gzip stream; .PKGINFO inside it
        # carries the data stream hash, chaining integrity).
        import zlib
        rest = data
        control = None
        for _ in range(2):
            decomp = zlib.decompressobj(31)
            decomp.decompress(rest)
            control = rest[:len(rest) - len(decomp.unused_data)]
            rest = decomp.unused_data
        digest = base64.b64encode(
            hashlib.sha1(control).digest()).decode()
        if digest != expected[2:]:
            raise SystemExit("apk checksum mismatch: %s" % filename)
    return filename, data


def apk_entries(data):
    """(name, mode, body) entries from an .apk (data files only).

    Hardlinks (tar type 1) resolve to the target's body when
    the target is in the same package, else to a symlink:
    Alpine ships several drivers as hardlinks (g++ -> c++,
    triplet gcc names); skipping them silently removes tools.
    """
    entries = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        members = tf.getmembers()
        bodies = {}
        for member in members:
            if member.isfile():
                bodies[member.name] = tf.extractfile(member).read()
        for member in members:
            name = member.name
            if name.startswith("."):
                continue
            if member.isdir():
                entries.append((name.rstrip("/"), 0o40755, b""))
            elif member.issym():
                entries.append((name, 0o120777,
                                member.linkname.encode()))
            elif member.islnk():
                target = member.linkname
                if target in bodies:
                    entries.append(
                        (name, 0o100000 | (member.mode & 0o7777),
                         bodies[target]))
                else:
                    entries.append((name, 0o120777,
                                    ("/" + target).encode()))
            elif member.isfile():
                entries.append((name,
                                0o100000 | (member.mode & 0o7777),
                                bodies[name]))
    return entries


# ---- build -------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(REPO, "data", "qemu-guest"))
    ap.add_argument("--work", default="")
    args = ap.parse_args()
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    work = args.work or tempfile.mkdtemp(prefix="ceti-guest-")
    os.makedirs(work, exist_ok=True)
    print("work:", work)

    try:
        import pycdlib
    except ImportError:
        raise SystemExit("pycdlib required: pip install pycdlib")
    unsquashfs = os.environ.get("CETI_UNSQUASHFS") or shutil.which(
        "unsquashfs")
    if not unsquashfs:
        raise SystemExit(
            "unsquashfs required (squashfs-tools); set CETI_UNSQUASHFS")

    iso_path = os.path.join(work, "alpine-virt-3.21.3-x86_64.iso")
    if not os.path.exists(iso_path):
        download(ISO_URL, iso_path)
    iso_data = open(iso_path, "rb").read()
    if sha256_bytes(iso_data) != ISO_SHA256:
        raise SystemExit("ISO sha256 mismatch (expected %s)" % ISO_SHA256)
    print("iso sha256 verified")

    iso = pycdlib.PyCdlib()
    iso.open(iso_path)
    extracted = {}
    for src, name in (("/BOOT/VMLINUZ_VIRT.;1", "vmlinuz-virt"),
                      ("/BOOT/INITRAMFS_VIRT.;1", "initramfs-virt"),
                      ("/BOOT/MODLOOP_VIRT.;1", "modloop-virt")):
        dest = os.path.join(work, name)
        iso.get_file_from_iso(dest, iso_path=src)
        extracted[name] = open(dest, "rb").read()
    iso.close()

    # 9p modules from the modloop squashfs.
    modloop_dir = os.path.join(work, "modloop-x")
    subprocess.run([unsquashfs, "-d", modloop_dir, "-f",
                    os.path.join(work, "modloop-virt")],
                   check=True, capture_output=True)
    mod_roots = [d for d in os.listdir(os.path.join(modloop_dir, "modules"))
                 if d.endswith("-virt")]
    if len(mod_roots) != 1:
        raise SystemExit("unexpected modloop layout: %r" % mod_roots)
    mod_base = os.path.join(modloop_dir, "modules", mod_roots[0])
    module_entries = []
    for rel in MODULES:
        src = os.path.join(mod_base, rel)
        module_entries.append((
            "lib/modules/%s/%s" % (mod_roots[0], rel), 0o100644,
            open(src, "rb").read()))
    # virtio-net modules for network-permitted guests (included
    # when the modloop ships them; built-in kernels need none).
    net_modules = []
    for dirpath, _dirs, files in os.walk(mod_base):
        for name in files:
            if name in NET_MODULE_NAMES:
                rel = os.path.relpath(os.path.join(dirpath, name),
                                      mod_base)
                net_modules.append(rel)
    for rel in sorted(net_modules):
        module_entries.append((
            "lib/modules/%s/%s" % (mod_roots[0], rel), 0o100644,
            open(os.path.join(mod_base, rel), "rb").read()))
    print("modules:", [m[0] for m in module_entries])
    print("network modules:", net_modules or "(none; built-in?)")

    # Rootfs: Alpine initramfs entries.
    rootfs = {}
    for name, mode, body in read_cpio(gzip.decompress(
            extracted["initramfs-virt"])):
        rootfs[name] = (mode, body)

    # Packages: full userland closure (see GUEST_PACKAGES).
    index, provides = load_apkindex(work)
    resolved = resolve_packages(index, provides, GUEST_PACKAGES)
    packages = []
    for name in sorted(resolved):
        fields = resolved[name]
        filename, data = fetch_apk(fields, work)
        packages.append({"name": name, "version": fields["V"],
                         "sha256": sha256_bytes(data)})
        for ename, emode, ebody in apk_entries(data):
            rootfs[ename] = (emode, ebody)
    print("packages:", ", ".join(
        "%s-%s" % (p["name"], p["version"]) for p in packages))

    # Modules + agent + init.
    for name, mode, body in module_entries:
        rootfs[name] = (mode, body)
    guest_src = os.path.join(REPO, "scripts", "qemu-guest")
    rootfs["init"] = (0o100755, open(
        os.path.join(guest_src, "init.sh"), "rb").read())
    rootfs["usr/local/bin/ceti-guest-agent.py"] = (0o100755, open(
        os.path.join(guest_src, "ceti-guest-agent.py"), "rb").read())
    for d in ("workspace", "control", "usr/local/bin"):
        rootfs.setdefault(d, (0o40755, b""))
    # The kernel initramfs unpacker does not create missing
    # parent directories for file entries; synthesize them.
    for name in list(rootfs):
        parts = name.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            parent = "/".join(parts[:i])
            if parent and parent not in rootfs:
                rootfs[parent] = (0o40755, b"")

    # Hardening: no shadow data in the guest, no setuid/setgid
    # package files (the agent runs as guest root; the VM is
    # the boundary, setuid inside it buys nothing).
    for path in STRIPPED_PATHS:
        rootfs.pop(path, None)
    for name, (mode, body) in list(rootfs.items()):
        if mode & 0o170000 == 0o100000:  # regular file
            rootfs[name] = (0o100000 | (mode & 0o777), body)

    entries = [(name, mode, body)
               for name, (mode, body) in rootfs.items()]
    raw_cpio = write_cpio(entries)
    initramfs = gzip.compress(raw_cpio, compresslevel=9, mtime=0)

    kernel_path = os.path.join(out_dir, "vmlinuz-virt")
    initrd_path = os.path.join(out_dir, "initramfs-ceti.gz")
    with open(kernel_path, "wb") as f:
        f.write(extracted["vmlinuz-virt"])
    with open(initrd_path, "wb") as f:
        f.write(initramfs)
    manifest = {
        "guest": "ceti-qemu-guest/1",
        "alpine": "3.21.3 virt x86_64",
        "iso_url": ISO_URL,
        "iso_sha256": ISO_SHA256,
        "kernel": {"file": "vmlinuz-virt",
                   "sha256": sha256_bytes(extracted["vmlinuz-virt"])},
        "initramfs": {"file": "initramfs-ceti.gz",
                      "sha256": sha256_bytes(initramfs),
                      "bytes": len(initramfs),
                      "uncompressed_bytes": len(raw_cpio)},
        "packages": packages,
        "modules": [m[0] for m in module_entries],
        "network_modules": net_modules,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2)
    print("guest built:", out_dir)
    print("kernel sha256:", manifest["kernel"]["sha256"])
    print("initramfs sha256:", manifest["initramfs"]["sha256"],
          manifest["initramfs"]["bytes"], "bytes compressed,",
          manifest["initramfs"]["uncompressed_bytes"],
          "uncompressed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
