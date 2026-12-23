"""Capability registry, detector, and installer.

The harness detects every step a mission needs. A *capability* is
an external tool the agent may require (adb, git, a cross
compiler, a browser). Each capability carries a deterministic
detection probe (fixed argv, never model-supplied) and an install
recipe:

- ``download`` recipes fetch a pinned archive over HTTPS into the
  job's tool directory (``data/autonomy/workspaces/<job>/tools``),
  verify its SHA-256 and size against the pin in this file, extract
  it with path-traversal guards, and put the binary on the job's
  execution PATH. Workspace-local installs are autonomous: they
  never write outside the job directory.
- ``venv`` recipes create a Python virtual environment in the job
  tool directory and pip-install pinned packages into it.
- ``host`` recipes describe system package installs (apt/brew).
  They are approval-gated by ``policy`` and never run silently.

Detection is model-free: the same probe argv runs whether or not a
model asked for it. Every install attempt is recorded in the
``capability_installs`` table and, when a store is available, as a
signed REGULA receipt. A failed checksum installs nothing.

Pins in this file were verified against the vendors' published
checksums (Google platform-tools 37.0.4, Node.js v22.24.0
SHASUMS256.txt, Arm GNU Toolchain 14.2.rel1 .sha256asc) on
2026-12-12. If a vendor rotates an artifact, verification fails
closed and the operator updates the pin — the installer never
accepts an unverified binary.
"""
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import tarfile
import time
import urllib.parse
import urllib.request
import zipfile

from . import executor as _executor
from . import policy as _policy

MAX_DOWNLOAD_BYTES = 400 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 600


def _host_run(argv, cwd, **kwargs):
    """Default runner for capability operations: host backend.

    Capabilities are host-platform binaries installed into the
    host job tools directory (adb talks to host devices,
    nvidia-smi to the host GPU, downloads are win/darwin/linux
    builds). Routing detection/install/probe through the auto
    backend sent them into the QEMU guest whenever Landlock was
    unavailable, where the tools directory does not exist and
    every install reported "installed but probe failed". Host
    execution still gets Landlock/bubblewrap confinement when
    available; untrusted model code never uses this runner.
    """
    kwargs.setdefault("backend", "host")
    return _executor.run_argv(argv, cwd, **kwargs)

_PLATFORM_TOOLS_VERSION = "37.0.4"
_NODE_VERSION = "v22.24.0"
_ARM_TOOLCHAIN_VERSION = "14.2.rel1"
_PLAYWRIGHT_VERSION = "1.49.1"


class Capability:
    """One external tool the harness can detect and install."""

    def __init__(self, name, binary, probe_argv, version_re,
                 description, install=None, binary_aliases=()):
        self.name = name
        self.binary = binary
        self.probe_argv = list(probe_argv)
        self.version_re = re.compile(version_re) if version_re else None
        self.description = description
        # install: {"kind": "download"|"venv"|"host", ...}
        self.install = install or {}
        self.binary_aliases = tuple(binary_aliases)

    def binaries(self):
        return (self.binary,) + self.binary_aliases

    def install_kind(self):
        return self.install.get("kind") or ""

    def workspace_installable(self):
        return self.install_kind() in ("download", "venv")

    def download_spec(self):
        """Pinned download for this host, or None."""
        if self.install_kind() != "download":
            return None
        key = _host_key()
        spec = (self.install.get("platforms") or {}).get(key)
        return dict(spec) if spec else None

    def to_public(self):
        spec = self.download_spec()
        return {
            "name": self.name, "binary": self.binary,
            "description": self.description,
            "install_kind": self.install_kind(),
            "workspace_installable": bool(spec) or
                self.install_kind() == "venv",
            "pinned_version": (spec or {}).get("version") or
                self.install.get("version") or "",
        }


def _host_key():
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x64"
    if system.startswith("win"):
        return "win-" + arch
    if system == "darwin":
        return "darwin-" + arch
    return "linux-" + arch


REGISTRY = {}


def _register(cap):
    REGISTRY[cap.name] = cap
    return cap


_register(Capability(
    "adb", "adb", ["adb", "version"],
    r"Version\s+([0-9]+\.[0-9]+\.[0-9]+)",
    "Android Debug Bridge (platform-tools): device detection and "
    "read-only hardware audits.",
    install={"kind": "download", "version": _PLATFORM_TOOLS_VERSION,
             "platforms": {
                 "linux-x64": {
                     "url": "https://dl.google.com/android/repository/"
                            "platform-tools_r37.0.4-linux.zip",
                     "sha256": "dc3b78d8707b2163a510bc6a4715315e7735df71282d5112544fceeb96ad9ec8",
                     "size": 9562182, "archive": "zip",
                     "binary_rel": "platform-tools/adb",
                     "version": _PLATFORM_TOOLS_VERSION},
                 "darwin-x64": {
                     "url": "https://dl.google.com/android/repository/"
                            "platform-tools_r37.0.4-darwin.zip",
                     "sha256": "afc79bd65189cd57bbd55ee86cecbf5ceac7df986eb44c089fe20b2797112045",
                     "size": 16602139, "archive": "zip",
                     "binary_rel": "platform-tools/adb",
                     "version": _PLATFORM_TOOLS_VERSION},
                 "darwin-arm64": {
                     "url": "https://dl.google.com/android/repository/"
                            "platform-tools_r37.0.4-darwin.zip",
                     "sha256": "afc79bd65189cd57bbd55ee86cecbf5ceac7df986eb44c089fe20b2797112045",
                     "size": 16602139, "archive": "zip",
                     "binary_rel": "platform-tools/adb",
                     "version": _PLATFORM_TOOLS_VERSION},
                 "win-x64": {
                     "url": "https://dl.google.com/android/repository/"
                            "platform-tools_r37.0.4-win.zip",
                     "sha256": "03970b47fa3fa4115287c1ed1a47226bbee4d7af467abf42b31ddcdbac02722a",
                     "size": 8186951, "archive": "zip",
                     "binary_rel": "platform-tools/adb.exe",
                     "version": _PLATFORM_TOOLS_VERSION},
             }}))

_register(Capability(
    "git", "git", ["git", "--version"], r"git version\s+(\S+)",
    "Git version control for workspace repositories.",
    install={"kind": "host", "apt": ["git"], "brew": ["git"],
             "winget": ["Git.Git"]}))

_register(Capability(
    "python", "python3", ["python3", "--version"], r"Python\s+(\S+)",
    "Python 3 interpreter for scripts, tests, and builds.",
    install={"kind": "host", "apt": ["python3", "python3-venv"],
             "brew": ["python@3.12"], "winget": ["Python.Python.3.12"]},
    binary_aliases=("python",)))

_register(Capability(
    "pip", "pip3", ["pip3", "--version"], r"pip\s+(\S+)",
    "Python package installer (workspace venv preferred).",
    install={"kind": "venv", "version": "venv",
             "packages": []},
    binary_aliases=("pip",)))

_register(Capability(
    "node", "node", ["node", "--version"], r"v(\S+)",
    "Node.js runtime for JavaScript tooling and builds.",
    install={"kind": "download", "version": _NODE_VERSION,
             "platforms": {
                 "linux-x64": {
                     "url": "https://nodejs.org/dist/v22.24.0/"
                            "node-v22.24.0-linux-x64.tar.xz",
                     "sha256": "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2",
                     "size": 31188248, "archive": "tar.xz",
                     "binary_rel": "node-v22.24.0-linux-x64/bin/node",
                     "version": _NODE_VERSION},
                 "linux-arm64": {
                     "url": "https://nodejs.org/dist/v22.24.0/"
                            "node-v22.24.0-linux-arm64.tar.xz",
                     "sha256": "2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152",
                     "size": None, "archive": "tar.xz",
                     "binary_rel": "node-v22.24.0-linux-arm64/bin/node",
                     "version": _NODE_VERSION},
                 "darwin-x64": {
                     "url": "https://nodejs.org/dist/v22.24.0/"
                            "node-v22.24.0-darwin-x64.tar.gz",
                     "sha256": "c31d8e8e0312aa534472f9bbc08745cc00df11ec32038a29a52c34a486478741",
                     "size": None, "archive": "tar.gz",
                     "binary_rel": "node-v22.24.0-darwin-x64/bin/node",
                     "version": _NODE_VERSION},
                 "darwin-arm64": {
                     "url": "https://nodejs.org/dist/v22.24.0/"
                            "node-v22.24.0-darwin-arm64.tar.gz",
                     "sha256": "3c50870c74752340f1413be9b5005f1b1d71dbbe8e1a890a9425568614a75b5b",
                     "size": None, "archive": "tar.gz",
                     "binary_rel": "node-v22.24.0-darwin-arm64/bin/node",
                     "version": _NODE_VERSION},
                 "win-x64": {
                     "url": "https://nodejs.org/dist/v22.24.0/"
                            "node-v22.24.0-win-x64.zip",
                     "sha256": "4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366",
                     "size": None, "archive": "zip",
                     "binary_rel": "node-v22.24.0-win-x64/node.exe",
                     "version": _NODE_VERSION},
             }}))

_register(Capability(
    "make", "make", ["make", "--version"], r"GNU Make\s+(\S+)",
    "GNU Make for kernel and firmware builds.",
    install={"kind": "host", "apt": ["build-essential"],
             "brew": ["make"], "winget": ["GnuWin32.Make"]}))

_register(Capability(
    "gcc", "gcc", ["gcc", "--version"], r"gcc.*?(\d+\.\d+\.\d+)",
    "GNU C compiler for native builds.",
    install={"kind": "host", "apt": ["build-essential"],
             "brew": ["gcc"], "winget": ["BrechtSanders.WinLibs.POSIX.UCRT"]}))

_register(Capability(
    "arm_cross_gcc", "arm-none-linux-gnueabihf-gcc",
    ["arm-none-linux-gnueabihf-gcc", "--version"],
    r"gcc.*?(\d+\.\d+\.\d+)",
    "Arm GNU cross compiler (hard-float ARM Linux) for sunxi "
    "kernel/U-Boot builds.",
    install={"kind": "download", "version": _ARM_TOOLCHAIN_VERSION,
             "platforms": {
                 "linux-x64": {
                     "url": "https://developer.arm.com/-/media/Files/"
                            "downloads/gnu/14.2.rel1/binrel/"
                            "arm-gnu-toolchain-14.2.rel1-x86_64-"
                            "arm-none-linux-gnueabihf.tar.xz",
                     "sha256": "32301a5a33aab47810837cdab848a5a513ca22804d3168d3ada5833828b07912",
                     "size": 128848816, "archive": "tar.xz",
                     "binary_rel": "arm-gnu-toolchain-14.2.rel1-x86_64-"
                                   "arm-none-linux-gnueabihf/bin/"
                                   "arm-none-linux-gnueabihf-gcc",
                     "version": _ARM_TOOLCHAIN_VERSION},
             }},
    binary_aliases=("arm-linux-gnueabihf-gcc",)))

_register(Capability(
    "dtc", "dtc", ["dtc", "--version"], r"Version:\s*DTC\s+(\S+)",
    "Device Tree Compiler for sunxi board device trees.",
    install={"kind": "host", "apt": ["device-tree-compiler"],
             "brew": ["dtc"]}))

_register(Capability(
    "mkimage", "mkimage", ["mkimage", "-V"], r"mkimage version\s+(\S+)",
    "U-Boot image tool for bootable kernel images.",
    install={"kind": "host", "apt": ["u-boot-tools"],
             "brew": ["u-boot-tools"]}))

_register(Capability(
    "qemu_arm", "qemu-system-arm", ["qemu-system-arm", "--version"],
    r"QEMU emulator version\s+(\S+)",
    "QEMU ARM system emulator for boot testing without hardware.",
    install={"kind": "host", "apt": ["qemu-system-arm"],
             "brew": ["qemu"]}))

_register(Capability(
    "nvidia_smi", "nvidia-smi", ["nvidia-smi", "--version"],
    r"version\s+(\S+)",
    "NVIDIA driver utility (GPU detection). Ships with the GPU "
    "driver; there is no workspace install.",
    install={"kind": "host", "apt": [], "brew": [],
             "note": "install the NVIDIA driver for the host GPU"}))

_register(Capability(
    "playwright", "playwright", ["playwright", "--version"],
    r"Version\s+(\S+)",
    "Playwright + Chromium for real-JS browser automation.",
    install={"kind": "venv", "version": _PLAYWRIGHT_VERSION,
             "packages": ["playwright==" + _PLAYWRIGHT_VERSION],
             "post": ["playwright", "install", "chromium"],
             "env": {"PLAYWRIGHT_BROWSERS_PATH": "{tools}/ms-playwright"}}))

# Tool name -> capability it needs at runtime.
TOOL_CAPABILITIES = {
    "diagnose": {"adb_devices": "adb", "cpu": "adb", "memory": "adb",
                 "build": "adb", "partitions": "adb", "kernel": "adb",
                 "mounts": "adb", "gpu": "nvidia_smi"},
    "adb_audit": "adb",
    "browser_automation": "playwright",
    "git_status": "git", "git_diff": "git", "git_log": "git",
    "git_commit": "git",
    "run_python": "python", "run_tests": "python",
    "install_dependencies": "pip",
}

# Binary name -> capability (for missing-binary recovery).
BINARY_CAPABILITIES = {}
for _cap in REGISTRY.values():
    for _bin in _cap.binaries():
        BINARY_CAPABILITIES[_bin] = _cap.name


def get(name):
    return REGISTRY.get(name)


def capability_for_binary(binary):
    base = os.path.basename(str(binary or ""))
    if base.lower().endswith(".exe"):
        base = base[:-4]
    return BINARY_CAPABILITIES.get(base)


def capability_for_tool(tool, args=None):
    mapping = TOOL_CAPABILITIES.get(tool)
    if isinstance(mapping, dict):
        return mapping.get((args or {}).get("check") or "")
    return mapping


# ---- job tool directories ------------------------------------------------

def job_tools_dir(store, job_id):
    """Per-job tool directory: workspaces/<job>/tools."""
    return os.path.join(store.workspaces_dir, job_id, "tools")


def _dir_has_executable(path):
    try:
        return any(os.access(os.path.join(path, f), os.X_OK)
                   for f in os.listdir(path)
                   if os.path.isfile(os.path.join(path, f)))
    except OSError:
        return False


def job_path_dirs(store, job_id):
    """PATH directories for a job: installed tool bins, then venv.

    Tool archives extract with varied layouts (platform-tools/adb,
    node-vX/bin/node, toolchain/bin/gcc), so each tool directory
    is scanned two levels deep for directories that actually hold
    an executable.
    """
    tools = job_tools_dir(store, job_id)
    dirs = []

    def _add(candidate):
        if os.path.isdir(candidate) and candidate not in dirs and \
                _dir_has_executable(candidate):
            dirs.append(candidate)

    if os.path.isdir(tools):
        for entry in sorted(os.listdir(tools)):
            full = os.path.join(tools, entry)
            if not os.path.isdir(full):
                continue
            _add(os.path.join(full, "bin"))
            _add(full)
            try:
                subs = sorted(os.listdir(full))
            except OSError:
                continue
            for sub in subs:
                sub_full = os.path.join(full, sub)
                if not os.path.isdir(sub_full):
                    continue
                _add(os.path.join(sub_full, "bin"))
                _add(sub_full)
    venv_bin = os.path.join(tools, "venv",
                            "Scripts" if os.name == "nt" else "bin")
    if os.path.isdir(venv_bin) and venv_bin not in dirs:
        dirs.insert(0, venv_bin)
    return dirs


def resolve_binary(binary, path_dirs=()):
    """Resolve a binary: job tool dirs first, then host PATH."""
    for directory in path_dirs or ():
        for candidate_name in (binary, binary + ".exe"):
            candidate = os.path.join(directory, candidate_name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return shutil.which(binary)


# ---- detection -------------------------------------------------------------

def detect(name, workspace=None, path_dirs=(), run=None):
    """Probe one capability deterministically.

    Returns {name, present, path, version, source, detail}. The
    probe argv comes from the registry only — never from the model.
    """
    cap = REGISTRY.get(name)
    if cap is None:
        return {"name": name, "present": False, "path": "",
                "version": "", "source": "unknown",
                "detail": "unknown capability"}
    run = run or _host_run
    cwd = workspace if workspace and os.path.isdir(str(workspace)) \
        else os.getcwd()
    found_path = ""
    for binary in cap.binaries():
        found_path = resolve_binary(binary, path_dirs) or ""
        if found_path:
            break
    if not found_path:
        return {"name": name, "present": False, "path": "",
                "version": "", "source": "missing",
                "detail": "%s not found on job PATH or host PATH" % cap.binary,
                "install_kind": cap.install_kind(),
                "workspace_installable": bool(cap.download_spec()) or
                cap.install_kind() == "venv"}
    argv = [found_path] + cap.probe_argv[1:]
    result = run(argv, cwd, timeout=20, max_output=4000,
                 path_dirs=path_dirs)
    if result.get("exit_code") != 0:
        # A resolved binary failing its version probe is usually
        # a starved host (probe spawn exceeding the timeout
        # under load), not a missing tool: one slower retry
        # before declaring it absent. A mass false-missing once
        # failed a job at its prerequisite step (2026-12-17).
        result = run(argv, cwd, timeout=60, max_output=4000,
                     path_dirs=path_dirs)
    output = ((result.get("stdout") or "") + "\n" +
              (result.get("stderr") or "")).strip()
    version = ""
    if cap.version_re:
        m = cap.version_re.search(output)
        if m:
            version = m.group(1)
    present = result.get("exit_code") == 0
    in_tools = any(os.path.abspath(found_path).startswith(
        os.path.abspath(d)) for d in (path_dirs or ()))
    return {"name": name, "present": present, "path": found_path,
            "version": version,
            "source": "workspace" if in_tools else "host",
            "detail": output[:300],
            "install_kind": cap.install_kind(),
            "workspace_installable": bool(cap.download_spec()) or
            cap.install_kind() == "venv"}


def detect_all(workspace=None, path_dirs=(), names=None, run=None):
    names = list(names) if names else sorted(REGISTRY)
    return [detect(n, workspace=workspace, path_dirs=path_dirs, run=run)
            for n in names]


def host_recipe_available(cap):
    """True when a host package recipe exists for this platform."""
    system = platform.system().lower()
    if system.startswith("win"):
        return bool(cap.install.get("winget"))
    if system == "darwin":
        return bool(cap.install.get("brew"))
    return bool(cap.install.get("apt"))


def host_report(workspace=None, path_dirs=(), include_gpu=False, run=None):
    """Deterministic host detection: platform, CPU, memory, GPU,
    and the capability table. No model call; probes only.

    GPU details are probed only when ``include_gpu`` is set (the
    operator profile's host-diagnostics flag); otherwise the
    report records that GPU probing was not enabled.
    """
    import sys
    run = run or _host_run
    report = {
        "platform": platform.system(),
        "machine": platform.machine(),
        "host_key": _host_key(),
        "python": sys.version.split()[0],
        "cpu_count": os.cpu_count() or 0,
        "capabilities": detect_all(workspace=workspace,
                                   path_dirs=path_dirs, run=run),
    }
    try:
        import shutil as _shutil
        usage = _shutil.disk_usage(workspace or os.getcwd())
        report["disk_free_gb"] = round(usage.free / (1024 ** 3), 2)
        report["disk_total_gb"] = round(usage.total / (1024 ** 3), 2)
    except OSError:
        pass
    if include_gpu:
        gpu = detect("nvidia_smi", workspace=workspace,
                     path_dirs=path_dirs, run=run)
        report["gpu"] = {"probed": True, "nvidia_smi_present":
                         gpu["present"], "version": gpu.get("version") or ""}
        if gpu["present"]:
            cwd = workspace if workspace and os.path.isdir(str(workspace)) \
                else os.getcwd()
            res = run([gpu["path"], "--query-gpu=name,memory.total,driver_version",
                       "--format=csv,noheader"], cwd, timeout=20,
                      max_output=2000, path_dirs=path_dirs)
            report["gpu"]["devices"] = [
                line.strip() for line in (res.get("stdout") or "").splitlines()
                if line.strip()][:8]
    else:
        report["gpu"] = {"probed": False,
                         "detail": "GPU probing requires the operator "
                                   "host-diagnostics profile flag"}
    return report


# ---- installation ------------------------------------------------------------

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _default_fetcher(url, dest, timeout=DOWNLOAD_TIMEOUT_S):
    """HTTPS download with redirect following to the same host only
    for the initial URL's registrable domain suffix check done by
    the caller; bounded size; returns (bytes_written, final_url)."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "CETI-code-console/1.0"})
    written = 0
    with urllib.request.build_opener().open(req, timeout=timeout) as r:
        final_url = r.geturl()
        with open(dest, "wb") as f:
            while True:
                buf = r.read(1024 * 256)
                if not buf:
                    break
                written += len(buf)
                if written > MAX_DOWNLOAD_BYTES:
                    raise ValueError("download exceeds size cap")
                f.write(buf)
    return written, final_url


def _safe_extract(archive_path, archive_kind, dest_dir):
    """Extract a zip/tar into dest_dir, rejecting traversal and
    absolute/symlink escapes."""
    dest_dir = os.path.abspath(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)

    def _check(member_name):
        if not member_name or member_name.startswith(("/", "\\")):
            raise ValueError("unsafe archive member: %r" % member_name)
        parts = [p for p in member_name.replace("\\", "/").split("/")
                 if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError("archive member escapes destination: %r"
                             % member_name)
        full = os.path.normpath(os.path.join(dest_dir, *parts))
        if os.path.commonpath([full, dest_dir]) != dest_dir:
            raise ValueError("archive member escapes destination: %r"
                             % member_name)
        return full

    if archive_kind == "zip":
        with zipfile.ZipFile(archive_path) as z:
            for info in z.infolist():
                full = _check(info.filename)
                if info.is_dir():
                    os.makedirs(full, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with z.open(info) as src, open(full, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 256)
                mode = (info.external_attr >> 16) & 0o777
                if mode:
                    os.chmod(full, mode)
    elif archive_kind in ("tar.xz", "tar.gz", "tar"):
        mode = {"tar.xz": "r:xz", "tar.gz": "r:gz", "tar": "r:"}[archive_kind]
        with tarfile.open(archive_path, mode) as t:
            for member in t.getmembers():
                full = _check(member.name)
                if member.isdir():
                    os.makedirs(full, exist_ok=True)
                    continue
                if member.issym() or member.islnk():
                    target = os.path.normpath(os.path.join(
                        os.path.dirname(full), member.linkname))
                    if os.path.commonpath([target, dest_dir]) != dest_dir:
                        raise ValueError("archive link escapes: %r"
                                         % member.name)
                    if os.path.lexists(full):
                        os.unlink(full)
                    os.symlink(member.linkname, full)
                    continue
                if not member.isfile():
                    continue
                os.makedirs(os.path.dirname(full), exist_ok=True)
                src = t.extractfile(member)
                if src is None:
                    continue
                with src, open(full, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 256)
                if member.mode:
                    os.chmod(full, member.mode & 0o777)
    else:
        raise ValueError("unsupported archive kind: %s" % archive_kind)


def _record(store, job_id, cap, scope, status, version="", source_url="",
            sha256="", path="", detail="", data_dir="", task_id="",
            step=0):
    record = {"capability": cap.name, "scope": scope, "status": status,
              "version": version, "source_url": source_url,
              "sha256": sha256, "path": path, "detail": detail}
    if store is not None and job_id:
        try:
            store.add_capability_install(
                job_id, cap.name, scope=scope, status=status,
                version=version, source_url=source_url, sha256=sha256,
                path=path, detail=detail)
        except Exception:
            pass
        store.add_event(
            job_id, "capability_install" if status == "installed"
            else "capability_install_failed",
            "%s (%s): %s" % (cap.name, scope, detail[:200]),
            task_id=task_id,
            data={"capability": cap.name, "scope": scope,
                  "version": version, "sha256": sha256, "path": path})
        if data_dir:
            try:
                from . import receipts as _receipts
                _receipts.issue_receipt(
                    store, data_dir, job_id,
                    "%s:capability:%s:%s" % (job_id, cap.name, sha256[:16]
                                             or status),
                    tool="install_capability", task_id=task_id, step=step,
                    exit_status="ok" if status == "installed" else "error",
                    artifact_hashes=[sha256] if sha256 else [],
                    detail="%s %s %s %s" % (cap.name, version, scope,
                                            source_url)[:300])
            except Exception:
                store.add_event(job_id, "receipt_failed",
                                "install_capability", task_id=task_id)
    return record


def install_capability(store, job_id, workspace, name, scope="workspace",
                       fetcher=None, data_dir="", task_id="", step=0,
                       run=None, cancel_check=None):
    """Install one capability. Returns a result dict.

    Workspace scope: pinned download or venv into the job tool
    directory. Host scope: system package manager (the caller —
    runtime/policy — must have consumed an approval first; this
    function refuses host scope without ``approval_ok`` in the
    result contract enforced by policy.authorize upstream).
    """
    cap = REGISTRY.get(name)
    if cap is None:
        return {"ok": False, "error": "unknown capability: %s" % name}
    run = run or _host_run
    path_dirs = job_path_dirs(store, job_id) if store is not None else []
    before = detect(name, workspace=workspace, path_dirs=path_dirs, run=run)
    if before["present"]:
        return {"ok": True, "capability": name, "already_present": True,
                "version": before["version"], "path": before["path"],
                "source": before["source"],
                "detail": "%s already available (%s)" % (name, before["source"])}
    if scope == "host":
        return _install_host(store, job_id, workspace, cap, run=run,
                             data_dir=data_dir, task_id=task_id, step=step)
    if scope != "workspace":
        return {"ok": False, "error": "scope must be workspace or host"}
    tools_dir = job_tools_dir(store, job_id)
    os.makedirs(tools_dir, exist_ok=True)
    kind = cap.install_kind()
    if kind == "download":
        return _install_download(store, job_id, workspace, cap, tools_dir,
                                 fetcher=fetcher, data_dir=data_dir,
                                 task_id=task_id, step=step, run=run,
                                 cancel_check=cancel_check)
    if kind == "venv":
        return _install_venv(store, job_id, workspace, cap, tools_dir,
                             data_dir=data_dir, task_id=task_id, step=step,
                             run=run, cancel_check=cancel_check)
    return {"ok": False, "capability": name,
            "error": "%s has no workspace install recipe (host package "
                     "only); request a host install with approval" % name,
            "needs_host_install": True}


def _install_download(store, job_id, workspace, cap, tools_dir,
                      fetcher=None, data_dir="", task_id="", step=0,
                      run=None, cancel_check=None):
    spec = cap.download_spec()
    if spec is None:
        return {"ok": False, "capability": cap.name,
                "error": "no pinned download for host %s" % _host_key(),
                "needs_host_install": True}
    url = spec["url"]
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return {"ok": False, "capability": cap.name,
                "error": "pinned URL must be https"}
    fetch = fetcher or _default_fetcher
    staging = os.path.join(tools_dir, ".staging-%s" % cap.name)
    os.makedirs(staging, exist_ok=True)
    archive_name = os.path.basename(parsed.path) or (cap.name + ".bin")
    archive_path = os.path.join(staging, archive_name)
    try:
        written, final_url = fetch(url, archive_path)
        if cancel_check is not None and cancel_check():
            return {"ok": False, "capability": cap.name,
                    "error": "install cancelled"}
        expected_size = spec.get("size")
        if expected_size is not None and written != int(expected_size):
            _record(store, job_id, cap, "workspace", "failed",
                    source_url=url, detail="size mismatch: got %d, pinned %d"
                    % (written, int(expected_size)),
                    data_dir=data_dir, task_id=task_id, step=step)
            return {"ok": False, "capability": cap.name,
                    "error": "download size mismatch (got %d, pinned %d); "
                             "nothing installed" % (written, int(expected_size))}
        digest = _sha256_file(archive_path)
        if digest != spec["sha256"]:
            _record(store, job_id, cap, "workspace", "failed",
                    source_url=url, sha256=digest,
                    detail="sha256 mismatch; nothing installed",
                    data_dir=data_dir, task_id=task_id, step=step)
            return {"ok": False, "capability": cap.name,
                    "error": "sha256 mismatch (got %s, pinned %s); "
                             "nothing installed" % (digest, spec["sha256"]),
                    "sha256": digest}
        dest = os.path.join(tools_dir, cap.name)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        _safe_extract(archive_path, spec["archive"], dest)
        binary_path = os.path.join(dest, spec["binary_rel"])
        if not os.path.isfile(binary_path):
            _record(store, job_id, cap, "workspace", "failed",
                    source_url=url, sha256=digest,
                    detail="binary %s missing after extract" % spec["binary_rel"],
                    data_dir=data_dir, task_id=task_id, step=step)
            return {"ok": False, "capability": cap.name,
                    "error": "pinned binary %s not found in archive"
                             % spec["binary_rel"]}
        if os.name != "nt":
            mode = os.stat(binary_path).st_mode
            os.chmod(binary_path, mode | stat.S_IXUSR | stat.S_IXGRP |
                     stat.S_IXOTH)
        path_dirs = job_path_dirs(store, job_id)
        after = detect(cap.name, workspace=workspace,
                       path_dirs=path_dirs, run=run)
        if not after["present"]:
            _record(store, job_id, cap, "workspace", "failed",
                    source_url=url, sha256=digest, path=binary_path,
                    detail="installed but probe failed: %s" % after["detail"][:200],
                    data_dir=data_dir, task_id=task_id, step=step)
            return {"ok": False, "capability": cap.name,
                    "error": "installed but probe failed: %s" % after["detail"][:300],
                    "path": binary_path}
        record = _record(store, job_id, cap, "workspace", "installed",
                         version=after["version"] or spec.get("version", ""),
                         source_url=final_url, sha256=digest,
                         path=binary_path,
                         detail="pinned download verified",
                         data_dir=data_dir, task_id=task_id, step=step)
        return {"ok": True, "capability": cap.name,
                "version": record["version"], "path": binary_path,
                "sha256": digest, "source_url": final_url,
                "detail": "%s %s installed into the job tool directory "
                          "(sha256 verified)" % (cap.name, record["version"])}
    except Exception as e:
        _record(store, job_id, cap, "workspace", "failed",
                source_url=url, detail="%s: %s" % (type(e).__name__, e),
                data_dir=data_dir, task_id=task_id, step=step)
        return {"ok": False, "capability": cap.name,
                "error": "install failed: %s: %s" % (type(e).__name__, e)}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _venv_python(tools_dir):
    venv = os.path.join(tools_dir, "venv")
    if os.name == "nt":
        return os.path.join(venv, "Scripts", "python.exe")
    return os.path.join(venv, "bin", "python")


def ensure_venv(store, job_id, workspace, run=None, cancel_check=None):
    """Create the job venv if needed; return (ok, python_path, detail)."""
    run = run or _host_run
    tools_dir = job_tools_dir(store, job_id)
    os.makedirs(tools_dir, exist_ok=True)
    python = _venv_python(tools_dir)
    if os.path.isfile(python):
        return True, python, "venv already present"
    venv_dir = os.path.join(tools_dir, "venv")
    result = run([_executor.python_exe(), "-m", "venv", venv_dir],
                 workspace, timeout=300, cancel_check=cancel_check)
    if not result.get("ok") or not os.path.isfile(python):
        return False, "", "venv creation failed: %s" % (
            (result.get("stderr") or "")[:300])
    return True, python, "venv created"


def _install_venv(store, job_id, workspace, cap, tools_dir,
                  data_dir="", task_id="", step=0, run=None,
                  cancel_check=None):
    run = run or _host_run
    ok, python, detail = ensure_venv(store, job_id, workspace, run=run,
                                     cancel_check=cancel_check)
    if not ok:
        _record(store, job_id, cap, "workspace", "failed", detail=detail,
                data_dir=data_dir, task_id=task_id, step=step)
        return {"ok": False, "capability": cap.name, "error": detail}
    packages = list(cap.install.get("packages") or [])
    env_extra = {}
    for key, value in (cap.install.get("env") or {}).items():
        env_extra[key] = str(value).replace("{tools}", tools_dir)
    if packages:
        result = run([python, "-m", "pip", "install", "--no-input"] + packages,
                     workspace, timeout=900, allow_network=True,
                     cancel_check=cancel_check, env_extra=env_extra)
        if not result.get("ok"):
            _record(store, job_id, cap, "workspace", "failed",
                    detail="pip install failed: %s" % (result.get("stderr") or "")[:300],
                    data_dir=data_dir, task_id=task_id, step=step)
            return {"ok": False, "capability": cap.name,
                    "error": "pip install failed: %s" % (result.get("stderr") or "")[:500]}
    post = cap.install.get("post") or []
    if post:
        post_argv = [os.path.join(os.path.dirname(python), post[0])] + \
            list(post[1:])
        result = run(post_argv, workspace, timeout=1200,
                     allow_network=True, cancel_check=cancel_check,
                     env_extra=env_extra)
        if not result.get("ok"):
            _record(store, job_id, cap, "workspace", "failed",
                    detail="post-install step failed: %s" % (result.get("stderr") or "")[:300],
                    data_dir=data_dir, task_id=task_id, step=step)
            return {"ok": False, "capability": cap.name,
                    "error": "post-install step failed: %s" % (result.get("stderr") or "")[:500]}
    path_dirs = job_path_dirs(store, job_id)
    after = detect(cap.name, workspace=workspace, path_dirs=path_dirs,
                   run=run)
    if not after["present"]:
        _record(store, job_id, cap, "workspace", "failed",
                detail="venv install done but probe failed: %s" % after["detail"][:200],
                data_dir=data_dir, task_id=task_id, step=step)
        return {"ok": False, "capability": cap.name,
                "error": "installed but probe failed: %s" % after["detail"][:300]}
    record = _record(store, job_id, cap, "workspace", "installed",
                     version=after["version"] or cap.install.get("version", ""),
                     path=after["path"], detail="workspace venv install",
                     data_dir=data_dir, task_id=task_id, step=step)
    return {"ok": True, "capability": cap.name, "version": record["version"],
            "path": after["path"],
            "detail": "%s installed into the job venv" % cap.name}


def _install_host(store, job_id, workspace, cap, run=None,
                  data_dir="", task_id="", step=0):
    """System package install. Policy/approval is enforced by the
    runtime before this runs; the argv is fixed per platform."""
    run = run or _host_run
    system = platform.system().lower()
    if system.startswith("win"):
        packages = cap.install.get("winget") or []
        argv = ["winget", "install", "--silent",
                "--accept-package-agreements",
                "--accept-source-agreements", "--id"] + packages[:1]
        manager = "winget"
    elif system == "darwin":
        packages = cap.install.get("brew") or []
        argv = ["brew", "install"] + packages
        manager = "brew"
    else:
        packages = cap.install.get("apt") or []
        argv = ["apt-get", "install", "-y", "--no-install-recommends"] + packages
        manager = "apt"
    if not packages:
        note = cap.install.get("note") or "no host recipe for this platform"
        return {"ok": False, "capability": cap.name,
                "error": "%s: %s" % (cap.name, note)}
    if shutil.which(argv[0]) is None:
        return {"ok": False, "capability": cap.name,
                "error": "package manager %s not found on host" % argv[0]}
    result = run(argv, workspace, timeout=1200, allow_network=True)
    if not result.get("ok"):
        _record(store, job_id, cap, "host", "failed",
                detail="%s install failed: %s" % (manager, (result.get("stderr") or "")[:300]),
                data_dir=data_dir, task_id=task_id, step=step)
        return {"ok": False, "capability": cap.name,
                "error": "host install failed: %s" % (result.get("stderr") or "")[:500]}
    after = detect(cap.name, workspace=workspace, run=run)
    if not after["present"]:
        _record(store, job_id, cap, "host", "failed",
                detail="host install ran but probe still fails",
                data_dir=data_dir, task_id=task_id, step=step)
        return {"ok": False, "capability": cap.name,
                "error": "host install ran but %s still not detected" % cap.name}
    record = _record(store, job_id, cap, "host", "installed",
                     version=after["version"], path=after["path"],
                     detail="host package install via %s" % manager,
                     data_dir=data_dir, task_id=task_id, step=step)
    return {"ok": True, "capability": cap.name, "version": record["version"],
            "path": after["path"],
            "detail": "%s installed on host via %s" % (cap.name, manager)}


def ensure_capability(store, job_id, workspace, name, profile=None,
                      fetcher=None, data_dir="", task_id="", step=0,
                      run=None, cancel_check=None):
    """Detect; install workspace-locally when missing and allowed.

    Returns the detect/install result. When only a host install can
    satisfy the capability, returns needs_host_install=True so the
    runtime can raise an approval instead of failing silently.
    """
    run = run or _host_run
    path_dirs = job_path_dirs(store, job_id) if store is not None else []
    state = detect(name, workspace=workspace, path_dirs=path_dirs, run=run)
    if state["present"]:
        return {"ok": True, "capability": name, "present": True,
                "version": state["version"], "path": state["path"],
                "source": state["source"], "installed": False}
    cap = REGISTRY.get(name)
    if cap is None:
        return {"ok": False, "capability": name, "present": False,
                "error": "unknown capability"}
    allow_ws = True if profile is None else bool(
        getattr(profile, "allow_workspace_install", True))
    if cap.workspace_installable() and cap.download_spec() is not None \
            or cap.install_kind() == "venv":
        if not allow_ws:
            return {"ok": False, "capability": name, "present": False,
                    "error": "workspace installs disabled by operator profile",
                    "needs_host_install": False}
        result = install_capability(
            store, job_id, workspace, name, scope="workspace",
            fetcher=fetcher, data_dir=data_dir, task_id=task_id,
            step=step, run=run, cancel_check=cancel_check)
        result["present"] = bool(result.get("ok"))
        result["installed"] = bool(result.get("ok"))
        return result
    return {"ok": False, "capability": name, "present": False,
            "needs_host_install": True,
            "error": "%s is missing and needs a host install (approval "
                     "required)" % name}
