"""Genuine OS isolation for workspace execution (Linux).

Three independent mechanisms, each probed by real enforcement in a
throwaway child before it is ever claimed:

- **Landlock LSM** (filesystem): the child is restricted to the job
  workspace (read/write/execute), job tool directories and system
  directories (read/execute), and a minimal ``/dev``. Everything
  else — home directories, other jobs, host config — is denied by
  the kernel, including through symlinks and interpreters.
- **Network namespace**: ``unshare(CLONE_NEWNET)`` gives the child
  a private network stack with no route off the box. Loopback is
  brought up inside the namespace so local IPC (an adb server the
  child starts itself, a test server) still works, while host
  services and the internet are unreachable.
- **Seccomp BPF**: blocks socket creation/connect/send (when
  network is disallowed) plus mount/ptrace/bpf/keyctl/
  perf_event_open/unshare/setns and module/kexec syscalls, so a
  compromised child cannot widen its own sandbox. ``io_uring``
  setup returns ENOSYS so libraries fall back to plain syscalls
  instead of bypassing the filter.

Honesty rules: a mechanism is reported available only after a
probe child proved enforcement (outside read denied, connect to a
parent listener failed, ``socket()`` raised EPERM). ``genuine``
requires Landlock filesystem isolation *and* network isolation
(netns or seccomp socket block), or a working bubblewrap. When a
requested mechanism fails in the child, the child exits 126 with a
``SANDBOX_FAIL:`` marker before exec — it never runs unsandboxed.

Landlock/netns/seccomp are Linux-only. On other platforms every
probe reports unavailable with a reason and the executor falls
back to ``restricted_subprocess``; policy then fails closed for
isolation-requiring actions. This module stays importable
cross-platform: all ctypes/syscall work is guarded.
"""
import os
import shutil
import struct
import subprocess
import sys

SANDBOX_FAIL_MARKER = "SANDBOX_FAIL:"
SANDBOX_EXIT_CODE = 126

_IS_LINUX = sys.platform.startswith("linux")

# ---- Landlock constants -------------------------------------------------
_LL_CREATE_RULESET_VERSION = 1
_LL_RULE_PATH_BENEATH = 1
_LL_EXECUTE = 1 << 0
_LL_WRITE_FILE = 1 << 1
_LL_READ_FILE = 1 << 2
_LL_READ_DIR = 1 << 3
_LL_REMOVE_DIR = 1 << 4
_LL_REMOVE_FILE = 1 << 5
_LL_MAKE_CHAR = 1 << 6
_LL_MAKE_DIR = 1 << 7
_LL_MAKE_REG = 1 << 8
_LL_MAKE_SOCK = 1 << 9
_LL_MAKE_FIFO = 1 << 10
_LL_MAKE_BLOCK = 1 << 11
_LL_MAKE_SYM = 1 << 12
_LL_REFER = 1 << 13        # ABI 2
_LL_TRUNCATE = 1 << 14     # ABI 3
_LL_IOCTL_DEV = 1 << 15    # ABI 4

_LL_BASE_RIGHTS = (_LL_EXECUTE | _LL_WRITE_FILE | _LL_READ_FILE |
                   _LL_READ_DIR | _LL_REMOVE_DIR | _LL_REMOVE_FILE |
                   _LL_MAKE_CHAR | _LL_MAKE_DIR | _LL_MAKE_REG |
                   _LL_MAKE_SOCK | _LL_MAKE_FIFO | _LL_MAKE_BLOCK |
                   _LL_MAKE_SYM)
_LL_RO_DIR = _LL_READ_FILE | _LL_READ_DIR | _LL_EXECUTE
_LL_RO_FILE = _LL_READ_FILE | _LL_EXECUTE
_LL_RW_FILE = _LL_READ_FILE | _LL_WRITE_FILE | _LL_EXECUTE | _LL_TRUNCATE

_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2
_CLONE_NEWNET = 0x40000000

# Syscall numbers per architecture.
_SYSCALLS = {
    "x86_64": {"create_ruleset": 444, "add_rule": 445, "restrict_self": 446},
    "aarch64": {"create_ruleset": 444, "add_rule": 445, "restrict_self": 446},
}
_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}

# Seccomp block lists. Network syscalls return EPERM; io_uring
# returns ENOSYS so runtimes fall back to filtered syscalls.
_SECCOMP_NET = {
    "x86_64": [41, 42, 43, 44, 46, 49, 50, 53, 288, 307],  # socket, connect,
    # accept, sendto, sendmsg, bind, listen, socketpair, accept4, sendmmsg
    "aarch64": [198, 199, 200, 201, 202, 203, 206, 211, 242, 269],
}
_SECCOMP_HARDEN = {
    "x86_64": [101, 103, 153, 155, 159, 161, 163, 164, 165, 166, 167, 168,
               169, 175, 176, 179, 212, 227, 237, 238, 246, 248, 249, 250,
               256, 272, 279, 298, 300, 303, 304, 308, 310, 311, 312, 313,
               321],
    "aarch64": [18, 39, 40, 41, 51, 58, 60, 89, 97, 104, 105, 106, 112, 116,
                117, 142, 171, 217, 218, 219, 224, 225, 235, 237, 238, 239,
                241, 262, 264, 265, 268, 270, 271, 272, 273, 280],
}
_SECCOMP_ENOSYS = {"x86_64": [425, 426, 427], "aarch64": [425, 426, 427]}

_SYSTEM_RO_DIRS = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/sys")
# /etc is NOT granted wholesale: it holds secrets (/etc/shadow,
# private keys, service credentials). Only the resolver/NSS/
# timezone files ordinary tools need are granted, file by file,
# plus the public CA bundle directory. /etc/passwd and /etc/group
# are world-readable by design and contain no secrets.
_ETC_RO_FILES = ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf",
                 "/etc/resolv.conf", "/etc/hosts", "/etc/localtime",
                 "/etc/ld.so.cache", "/etc/os-release", "/etc/gitconfig")
_ETC_RO_DIRS = ("/etc/ssl/certs",)
_PROC_RO_FILES = ("/proc/cpuinfo", "/proc/meminfo", "/proc/version",
                  "/proc/uptime", "/proc/loadavg", "/proc/stat",
                  "/proc/filesystems", "/proc/cmdline")
_DEV_RW_FILES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random",
                 "/dev/urandom", "/dev/tty", "/dev/ptmx", "/dev/console")
# /dev/shm is deliberately not granted: it is shared, world-writable
# space outside the workspace (a cross-job channel). Multiprocessing
# shared-memory semaphores therefore fail closed under the sandbox.
_DEV_RW_DIRS = ("/dev/pts", "/dev/bus/usb", "/dev/dri")


class SandboxUnavailable(Exception):
    """Raised when a requested sandbox mechanism cannot be applied."""


def _arch():
    import platform
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    return machine


def _libc():
    import ctypes
    return ctypes.CDLL(None, use_errno=True)


def _errno_reason(action):
    import ctypes
    err = ctypes.get_errno()
    return "%s failed: %s (errno %d)" % (action, os.strerror(err), err)


# ---- Landlock -------------------------------------------------------------

def landlock_abi():
    """Kernel Landlock ABI version, or None when unsupported."""
    if not _IS_LINUX or _arch() not in _SYSCALLS:
        return None
    try:
        libc = _libc()
        ret = libc.syscall(_SYSCALLS[_arch()]["create_ruleset"],
                           None, 0, _LL_CREATE_RULESET_VERSION)
        if ret < 0:
            return None
        return int(ret)
    except Exception:
        return None


def _handled_rights(abi):
    rights = _LL_BASE_RIGHTS
    if abi >= 2:
        rights |= _LL_REFER
    if abi >= 3:
        rights |= _LL_TRUNCATE
    if abi >= 4:
        rights |= _LL_IOCTL_DEV
    return rights


def _ruleset_attr_bytes(abi, handled):
    # struct landlock_ruleset_attr grows with the ABI: fs rights
    # (ABI 1), + net rights (ABI 5), + scoped (ABI 6). Pass the
    # exact size for this ABI; trailing fields stay zero.
    if abi >= 6:
        return struct.pack("<QQQ", handled, 0, 0)
    if abi >= 5:
        return struct.pack("<QQ", handled, 0)
    return struct.pack("<Q", handled)


def _apply_landlock(workspace, path_dirs=(), extra_ro=(), extra_rw=(),
                    abi=None):
    """Restrict the current process with Landlock. Raises on failure.

    Runs in the forked child (preexec) or in a probe child. Opens
    path fds itself so it works after Popen's fd closing.
    """
    import ctypes
    arch = _arch()
    if not _IS_LINUX or arch not in _SYSCALLS:
        raise SandboxUnavailable("Landlock requires Linux on x86_64/aarch64")
    if abi is None:
        abi = landlock_abi()
    if abi is None:
        raise SandboxUnavailable("Landlock not supported by this kernel")
    handled = _handled_rights(abi)
    libc = _libc()
    numbers = _SYSCALLS[arch]
    attr = _ruleset_attr_bytes(abi, handled)
    attr_buf = ctypes.create_string_buffer(attr, len(attr))
    ruleset_fd = libc.syscall(numbers["create_ruleset"], attr_buf,
                              len(attr), 0)
    if ruleset_fd < 0:
        raise SandboxUnavailable(_errno_reason("landlock_create_ruleset"))
    opened = []
    try:
        import fcntl
        fcntl.fcntl(ruleset_fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
        rules = []  # (path, rights, is_dir)

        def _add(path, rights, is_dir=None):
            if not path:
                return
            path = os.path.abspath(str(path))
            if not os.path.lexists(path):
                return
            if is_dir is None:
                is_dir = os.path.isdir(path)
            rules.append((path, rights & handled, is_dir))

        # Workspace: full rights (read/write/execute/make/remove/
        # truncate/refer/ioctl as the ABI supports).
        _add(workspace, handled, is_dir=True)
        # Job tool directories: read + execute.
        for directory in path_dirs or ():
            _add(directory, _LL_RO_DIR, is_dir=True)
        # System directories: read + execute.
        for directory in _SYSTEM_RO_DIRS:
            _add(directory, _LL_RO_DIR, is_dir=True)
        # /etc: individual non-secret files + public CA certs only.
        for etc_file in _ETC_RO_FILES:
            _add(etc_file, _LL_RO_FILE, is_dir=False)
        for etc_dir in _ETC_RO_DIRS:
            _add(etc_dir, _LL_RO_DIR, is_dir=True)
        # Debian/Ubuntu python's sitecustomize symlinks into
        # /etc/pythonX.Y/; grant just that file so interpreters
        # start without a permission-error banner.
        import glob as _glob
        for site_file in _glob.glob("/etc/python*/sitecustomize.py"):
            _add(site_file, _LL_RO_FILE, is_dir=False)
        # /proc: own process dir + a small set of host-info files.
        # The whole /proc tree is deliberately not granted: other
        # processes' environ/cmdline would leak parent secrets.
        _add("/proc/self", _LL_RO_DIR, is_dir=True)
        for proc_file in _PROC_RO_FILES:
            _add(proc_file, _LL_RO_FILE, is_dir=False)
        _add("/proc/driver", _LL_RO_DIR, is_dir=True)
        # Minimal /dev.
        for dev_file in _DEV_RW_FILES:
            _add(dev_file, _LL_RW_FILE | _LL_IOCTL_DEV, is_dir=False)
        for dev_dir in _DEV_RW_DIRS:
            _add(dev_dir, handled, is_dir=True)
        # GPU device nodes when present (nvidia-smi diagnostics).
        try:
            for name in os.listdir("/dev"):
                if name.startswith("nvidia"):
                    _add(os.path.join("/dev", name),
                         _LL_RW_FILE | _LL_IOCTL_DEV, is_dir=False)
        except OSError:
            pass
        for directory in extra_ro or ():
            _add(directory, _LL_RO_DIR, is_dir=None)
        for directory in extra_rw or ():
            _add(directory, handled, is_dir=None)

        seen = set()
        for path, rights, is_dir in rules:
            if not rights:
                continue
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue
            opened.append(fd)
            try:
                st = os.fstat(fd)
                key = (st.st_dev, st.st_ino)
            except OSError:
                key = None
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            if not is_dir:
                # Directory-only rights are invalid on files.
                rights &= (_LL_EXECUTE | _LL_WRITE_FILE | _LL_READ_FILE |
                           _LL_TRUNCATE | _LL_IOCTL_DEV)
                if not rights:
                    continue
            rule_buf = ctypes.create_string_buffer(16)
            struct.pack_into("<Qi", rule_buf, 0, rights, fd)
            ret = libc.syscall(numbers["add_rule"], ruleset_fd,
                               _LL_RULE_PATH_BENEATH, rule_buf, 0)
            if ret != 0:
                raise SandboxUnavailable(
                    _errno_reason("landlock_add_rule(%s)" % path))
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise SandboxUnavailable(_errno_reason("prctl(NO_NEW_PRIVS)"))
        if libc.syscall(numbers["restrict_self"], ruleset_fd, 0) != 0:
            raise SandboxUnavailable(_errno_reason("landlock_restrict_self"))
    finally:
        for fd in opened:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(ruleset_fd)
        except OSError:
            pass


# ---- network namespace ------------------------------------------------------

def _apply_netns():
    """Unshare a private network namespace; raise on failure.

    Loopback is configured best-effort (address + up) so local IPC
    inside the namespace works; failure to configure loopback does
    not weaken isolation (nothing is reachable either way).
    """
    import ctypes
    libc = _libc()
    if libc.unshare(_CLONE_NEWNET) != 0:
        raise SandboxUnavailable(_errno_reason("unshare(CLONE_NEWNET)"))
    _bring_loopback_up(libc)


def _bring_loopback_up(libc):
    import ctypes
    import socket as _socket
    try:
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    except OSError:
        return
    try:
        fd = sock.fileno()
        # SIOCSIFADDR / SIOCSIFNETMASK / SIOCSIFFLAGS on "lo".
        for request, addr in ((0x8916, "127.0.0.1"), (0x891C, "255.0.0.0")):
            buf = ctypes.create_string_buffer(40)
            struct.pack_into("16s", buf, 0, b"lo")
            struct.pack_into("<H", buf, 16, _socket.AF_INET)
            struct.pack_into("4s", buf, 20, _socket.inet_aton(addr))
            libc.ioctl(fd, request, buf)
        buf = ctypes.create_string_buffer(40)
        struct.pack_into("16s", buf, 0, b"lo")
        struct.pack_into("<h", buf, 16, 0x1 | 0x40)  # IFF_UP | IFF_RUNNING
        libc.ioctl(fd, 0x8914, buf)
    except Exception:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


# ---- seccomp ------------------------------------------------------------------

_BPF_LD_W_ABS = 0x20
_BPF_JMP_JEQ_K = 0x15
_BPF_RET_K = 0x06
_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO = 0x00050000
_SECCOMP_RET_KILL_PROCESS = 0x80000000
_EPERM = 1
_ENOSYS = 38


def _build_seccomp_filter(block_network=True):
    """Classic-BPF seccomp program bytes, or None for unknown arch."""
    arch = _arch()
    if arch not in _AUDIT_ARCH:
        return None
    eperm = list(_SECCOMP_HARDEN[arch])
    if block_network:
        eperm += _SECCOMP_NET[arch]
    enosys = list(_SECCOMP_ENOSYS[arch])

    def _insn(code, jt, jf, k):
        return struct.pack("<HBBI", code, jt, jf, k)

    # Layout: LD arch, JEQ arch, LD nr, JEQ* (eperm), JEQ* (enosys),
    # RET ALLOW, RET ERRNO|EPERM, RET ERRNO|ENOSYS.
    header = 3
    ret_allow_idx = header + len(eperm) + len(enosys)
    ret_eperm_idx = ret_allow_idx + 1
    ret_enosys_idx = ret_allow_idx + 2
    program = [
        _insn(_BPF_LD_W_ABS, 0, 0, 4),  # arch
        _insn(_BPF_JMP_JEQ_K, 1, 0, _AUDIT_ARCH[arch]),
        _insn(_BPF_RET_K, 0, 0, _SECCOMP_RET_KILL_PROCESS),
        _insn(_BPF_LD_W_ABS, 0, 0, 0),  # nr
    ]
    # Recompute with the kill instruction included.
    header = 4
    ret_allow_idx = header + len(eperm) + len(enosys)
    ret_eperm_idx = ret_allow_idx + 1
    ret_enosys_idx = ret_allow_idx + 2
    idx = header
    for nr in eperm:
        program.append(_insn(_BPF_JMP_JEQ_K, ret_eperm_idx - idx - 1, 0, nr))
        idx += 1
    for nr in enosys:
        program.append(_insn(_BPF_JMP_JEQ_K, ret_enosys_idx - idx - 1, 0, nr))
        idx += 1
    program.append(_insn(_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW))
    program.append(_insn(_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _EPERM))
    program.append(_insn(_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _ENOSYS))
    return b"".join(program)


def _apply_seccomp(block_network=True, filter_bytes=None):
    """Install the seccomp filter; raise SandboxUnavailable on failure."""
    import ctypes
    if filter_bytes is None:
        filter_bytes = _build_seccomp_filter(block_network=block_network)
    if filter_bytes is None:
        raise SandboxUnavailable("seccomp: unsupported architecture %s"
                                 % _arch())
    libc = _libc()
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise SandboxUnavailable(_errno_reason("prctl(NO_NEW_PRIVS)"))
    count = len(filter_bytes) // 8
    buf = ctypes.create_string_buffer(filter_bytes, len(filter_bytes))
    fprog = ctypes.create_string_buffer(16)
    struct.pack_into("<H", fprog, 0, count)
    struct.pack_into("<Q", fprog, 8, ctypes.addressof(buf))
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, fprog, 0, 0) != 0:
        raise SandboxUnavailable(_errno_reason("prctl(SECCOMP)"))


# ---- probes -------------------------------------------------------------------

_PROBE_CACHE = None

_PROBE_CHILD_CODE = r"""
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("ceti_sandbox_probe", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
sys.exit(mod._probe_child(sys.argv[2], sys.argv[3:]))
"""


def _probe_child(mode, args):
    """Run one enforcement probe in this (throwaway) process.

    Returns 0 only when enforcement is proven, 1 otherwise. Prints
    a short reason line for the parent to surface.
    """
    try:
        if mode == "landlock":
            workspace, outside_secret = args[0], args[1]
            _apply_landlock(workspace)
            # Inside write must work.
            with open(os.path.join(workspace, "probe-inside.txt"), "w") as f:
                f.write("ok")
            # Outside read must be denied by the kernel.
            try:
                with open(outside_secret, "r") as f:
                    f.read()
                print("outside read was allowed")
                return 1
            except OSError:
                pass
            # Outside write must be denied.
            try:
                with open(os.path.join(os.path.dirname(outside_secret),
                                       "probe-escape.txt"), "w") as f:
                    f.write("escape")
                print("outside write was allowed")
                return 1
            except OSError:
                pass
            print("landlock enforced")
            return 0
        if mode == "netns":
            port = int(args[0])
            _apply_netns()
            import socket
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(3)
            try:
                sock.connect(("127.0.0.1", port))
                print("connect to parent listener succeeded inside netns")
                return 1
            except OSError:
                print("netns enforced")
                return 0
            finally:
                sock.close()
        if mode == "seccomp":
            _apply_seccomp(block_network=True)
            import socket
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.close()
                print("socket() was allowed under seccomp")
                return 1
            except OSError:
                pass
            # Ordinary file IO must still work.
            with open(os.path.join(args[0], "probe-inside.txt"), "w") as f:
                f.write("ok")
            print("seccomp enforced")
            return 0
    except Exception as e:
        print("%s: %s" % (type(e).__name__, e))
        return 1
    print("unknown probe mode")
    return 1


def _run_probe_child(mode, args, timeout=20):
    try:
        result = subprocess.run(
            [sys.executable, "-c", _PROBE_CHILD_CODE,
             os.path.abspath(__file__), mode] + [str(a) for a in args],
            shell=False, capture_output=True, text=True, timeout=timeout)
        detail = ((result.stdout or "") + (result.stderr or "")).strip()
        return result.returncode == 0, detail[-300:] or "probe child failed"
    except Exception as e:
        return False, "probe could not run: %s" % type(e).__name__


def _probe_bubblewrap():
    exe = shutil.which("bwrap")
    if not exe:
        return {"available": False, "reason": "bwrap not installed"}
    if os.name == "nt":
        return {"available": False, "reason": "bubblewrap requires Linux"}
    true_exe = shutil.which("true") or "/usr/bin/true"
    if not os.path.exists(true_exe):
        return {"available": False, "reason": "no true binary for bwrap probe"}
    try:
        r = subprocess.run(
            [exe, "--ro-bind", "/usr", "/usr", "--proc", "/proc",
             "--dev", "/dev", "--unshare-net", "--", true_exe],
            shell=False, capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return {"available": True,
                    "reason": "bwrap ran with --unshare-net (probed)"}
        return {"available": False,
                "reason": "bwrap present but namespace setup failed "
                          "(exit %s)" % r.returncode}
    except Exception as e:
        return {"available": False,
                "reason": "bwrap probe failed: %s" % type(e).__name__}


def _probe_job_object():
    """Windows Job Object availability (resource containment only).

    A Job Object caps processes/memory/CPU time and reaps the
    process tree on close; it does not confine the filesystem or
    the network, so it never contributes to ``genuine``.
    """
    if os.name != "nt":
        return {"available": False,
                "reason": "Windows Job Objects require Windows "
                          "(platform: %s)" % sys.platform}
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return {"available": False,
                    "reason": "CreateJobObjectW failed"}
        kernel32.CloseHandle(job)
        return {"available": True,
                "reason": "Job Object create/close probed; resource "
                          "containment only, not FS/network isolation"}
    except Exception as e:
        return {"available": False,
                "reason": "Job Object probe failed: %s"
                          % type(e).__name__}


def probe_isolation(force=False):
    """Probe every isolation mechanism by real enforcement (cached).

    Returns {"landlock": {...}, "netns": {...}, "seccomp": {...},
    "bubblewrap": {...}, "label": str, "genuine": bool}. A
    mechanism is available only when its probe child proved
    enforcement; ``genuine`` requires Landlock plus network
    isolation (netns or seccomp), or working bubblewrap.
    """
    global _PROBE_CACHE
    if _PROBE_CACHE is not None and not force:
        return _PROBE_CACHE
    if not _IS_LINUX:
        reason = "Linux-only mechanism (platform: %s)" % sys.platform
        result = {
            "landlock": {"available": False, "abi": None, "reason": reason},
            "netns": {"available": False, "reason": reason},
            "seccomp": {"available": False, "reason": reason},
            "bubblewrap": {"available": False, "reason": reason},
            "windows_job_object": _probe_job_object(),
            "label": "restricted_subprocess", "genuine": False,
            "host_label": "restricted_subprocess",
            "host_genuine": False}
        try:
            from . import qemu_sandbox as _qemu
            result["qemu"] = _qemu.probe_qemu()
            if result["qemu"]["available"]:
                # QEMU guest confinement is genuine isolation on
                # Windows too (9p workspace share + no NIC).
                result["label"] = _qemu.isolation_label(
                    result["qemu"]["accel"])
                result["genuine"] = True
        except Exception as e:
            result["qemu"] = {"available": False, "binary": None,
                              "accel": None,
                              "reason": "qemu probe failed: %s"
                                        % type(e).__name__}
        _PROBE_CACHE = result
        return result
    import tempfile
    abi = landlock_abi()
    landlock = {"available": False, "abi": abi,
                "reason": "Landlock not supported by this kernel"}
    netns = {"available": False, "reason": "not probed"}
    seccomp = {"available": False, "reason": "not probed"}
    with tempfile.TemporaryDirectory() as tmp:
        workspace = os.path.join(tmp, "workspace")
        os.makedirs(workspace)
        outside_secret = os.path.join(tmp, "outside-secret.txt")
        with open(outside_secret, "w") as f:
            f.write("probe secret")
        if abi is not None:
            ok, detail = _run_probe_child("landlock",
                                          [workspace, outside_secret])
            landlock = {"available": ok, "abi": abi,
                        "reason": detail if ok else
                        "Landlock probe failed: %s" % detail}
        # Netns: parent listener proves the child cannot reach us.
        import socket
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            ok, detail = _run_probe_child(
                "netns", [listener.getsockname()[1]])
            netns = {"available": ok,
                     "reason": detail if ok else
                     "network namespace probe failed: %s" % detail}
        except OSError as e:
            netns = {"available": False,
                     "reason": "could not create probe listener: %s" % e}
        finally:
            listener.close()
        if _arch() in _AUDIT_ARCH:
            ok, detail = _run_probe_child("seccomp", [workspace])
            seccomp = {"available": ok,
                       "reason": detail if ok else
                       "seccomp probe failed: %s" % detail}
        else:
            seccomp = {"available": False,
                       "reason": "seccomp: unsupported architecture %s"
                                 % _arch()}
    bubblewrap = _probe_bubblewrap()
    network_isolated = netns["available"] or seccomp["available"]
    # ABI < 3 cannot restrict truncate(), so filesystem isolation
    # is partial there and never labelled genuine.
    landlock_full = bool(landlock["available"] and (abi or 0) >= 3)
    genuine = bool((landlock_full and network_isolated)
                   or bubblewrap["available"])
    if landlock["available"]:
        parts = ["landlock" if landlock_full else "landlock-partial"]
        if netns["available"]:
            parts.append("netns")
        if seccomp["available"]:
            parts.append("seccomp")
        label = "+".join(parts)
    elif bubblewrap["available"]:
        label = "bubblewrap"
    else:
        label = "restricted_subprocess"
    # host_label/host_genuine describe host mechanisms only.
    # label/genuine are the EFFECTIVE isolation executions get:
    # when host mechanisms are not genuine but the QEMU guest
    # backend is available, auto execution runs in the guest, so
    # the effective label is the guest's (mirrors the non-Linux
    # branch above). Reporting restricted_subprocess while every
    # execution actually ran in a VM was a false label in the
    # other direction, and executor.isolation_label() disagreed
    # with the probe.
    result = {"landlock": landlock, "netns": netns, "seccomp": seccomp,
              "bubblewrap": bubblewrap, "label": label, "genuine": genuine,
              "host_label": label, "host_genuine": genuine}
    try:
        from . import qemu_sandbox as _qemu
        result["qemu"] = _qemu.probe_qemu()
        if not genuine and result["qemu"]["available"]:
            result["label"] = _qemu.isolation_label(
                result["qemu"]["accel"])
            result["genuine"] = True
    except Exception as e:
        result["qemu"] = {"available": False, "binary": None,
                          "accel": None,
                          "reason": "qemu probe failed: %s"
                                    % type(e).__name__}
    _PROBE_CACHE = result
    return result


def _reset_probe_cache():
    """Test seam: forget cached probe results."""
    global _PROBE_CACHE
    _PROBE_CACHE = None


def sandbox_available():
    """True when Landlock filesystem sandboxing can be applied."""
    return bool(probe_isolation()["landlock"]["available"])


def isolation_is_genuine(label=None):
    """True when ``label`` (default: this host's probe) is genuine.

    Genuine means kernel-enforced filesystem confinement plus
    network isolation, or bubblewrap. A bare ``landlock`` label
    (no network isolation) and ``restricted_subprocess`` are not
    genuine.
    """
    if label is None:
        return bool(probe_isolation()["genuine"])
    text = str(label).strip().lower()
    if text.startswith("qemu"):
        return True
    if text == "bubblewrap":
        return True
    if text.startswith("landlock+"):
        return "netns" in text or "seccomp" in text
    return False


# ---- preexec ------------------------------------------------------------------

def sandbox_preexec(workspace, path_dirs=(), allow_network=False,
                    extra_ro=(), extra_rw=(), seccomp_network=True):
    """Build a ``preexec_fn`` that sandboxes the child before exec.

    Applies, in order: no_new_privs, network namespace (unless
    ``allow_network``), Landlock filesystem confinement, and the
    seccomp filter (network syscalls blocked unless
    ``allow_network`` or ``seccomp_network`` is False — the adb
    local-IPC carve-out, where the namespace still isolates the
    network). Only mechanisms the probe proved available are
    requested; if any requested mechanism fails in the child, the
    child writes a ``SANDBOX_FAIL:`` marker to stderr and exits
    126 before exec (fail closed).

    Raises SandboxUnavailable in the parent when Landlock cannot
    be applied at all, so the executor can fall back or fail
    closed before spawning anything.
    """
    probe = probe_isolation()
    if not probe["landlock"]["available"]:
        raise SandboxUnavailable(
            "Landlock unavailable: %s" % probe["landlock"]["reason"])
    workspace = os.path.abspath(str(workspace))
    path_dirs = tuple(str(d) for d in (path_dirs or ()))
    extra_ro = tuple(str(d) for d in (extra_ro or ()))
    extra_rw = tuple(str(d) for d in (extra_rw or ()))
    use_netns = bool(probe["netns"]["available"]) and not allow_network
    use_seccomp = bool(probe["seccomp"]["available"])
    block_network = bool(use_seccomp and seccomp_network
                         and not allow_network)
    filter_bytes = (_build_seccomp_filter(block_network=block_network)
                    if use_seccomp else None)
    abi = probe["landlock"]["abi"]

    def _preexec():
        try:
            import ctypes
            libc = _libc()
            if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
                raise SandboxUnavailable(_errno_reason("prctl(NO_NEW_PRIVS)"))
            if use_netns:
                _apply_netns()
            _apply_landlock(workspace, path_dirs=path_dirs,
                            extra_ro=extra_ro, extra_rw=extra_rw, abi=abi)
            if use_seccomp:
                _apply_seccomp(block_network=block_network,
                               filter_bytes=filter_bytes)
        except BaseException as e:  # fail closed: never exec unsandboxed
            try:
                os.write(2, ("%s %s\n" % (SANDBOX_FAIL_MARKER, e)).encode(
                    "utf-8", "replace"))
            except OSError:
                pass
            os._exit(SANDBOX_EXIT_CODE)

    return _preexec
