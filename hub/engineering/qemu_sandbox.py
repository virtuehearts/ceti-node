"""QEMU guest-VM sandbox backend (Phase A.1, Windows primary).

Untrusted execution runs inside a QEMU guest (Alpine Linux,
kernel + custom initramfs built by scripts/build_qemu_guest.py).
The host shares exactly two directories into the guest over
virtio-9p: the job workspace (read/write) and a control
directory carrying request/response JSON. The guest has no
network interface unless the operator explicitly allows it
(user-mode slirp). Host paths outside the two shares do not
exist in the guest, so filesystem escape, host-file reads, and
network exfiltration fail by construction; the escape suite
(scripts/sandbox_escape_tests.py --backend qemu) verifies it.

One warm guest is kept per workspace and reused across tool
calls; a timeout kills the whole guest (process-group kill of
the QEMU process — confined to the group CETI started).

When QEMU or the guest image is unavailable this backend
reports unavailable and isolation-required work fails closed:
there is no unrestricted fallback, on any platform.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

GUEST_KERNEL = "vmlinuz-virt"
GUEST_INITRD = "initramfs-ceti.gz"
GUEST_MANIFEST = "manifest.json"

# Probe caches. guest_status hashes ~200 MB of kernel+initrd;
# probe_qemu runs on every guest tool call, so an unchanged
# image must not be re-hashed per call. The cache key is a
# stat signature (size, mtime_ns, inode) of the three guest
# files plus the manifest's own hash (the trust anchor is
# small): any rebuild or content change misses the cache and
# re-verifies in full.
_PROBE_LOCK = threading.Lock()
_GUEST_STATUS_CACHE = {}
_ACCEL_CACHE = {}

# QEMU children a kill could not reap inside its wait window
# (e.g. uninterruptible sleep). Tracked so a later sweep
# reaps them instead of leaving zombies behind.
_UNREAPED = []


class GuestCancelled(Exception):
    """Operator cancellation while the guest was booting/running.

    The guest is killed before this propagates; QemuGuest.run
    converts it into an executor-shaped cancelled result. The
    host executor has always honored cancel_check; the guest
    path ignoring it meant an operator interrupt during a long
    tool call waited for the tool to finish on its own.
    """


def _track_unreaped(proc):
    if proc is not None and proc not in _UNREAPED:
        _UNREAPED.append(proc)


def reap_unreaped():
    """Reap tracked QEMU children that have since exited."""
    for proc in list(_UNREAPED):
        try:
            if proc.poll() is not None:
                _UNREAPED.remove(proc)
        except Exception:
            pass
    return len(_UNREAPED)


def _pdeathsig_preexec(parent_pid):
    """preexec hook: the guest dies when its worker dies.

    Guests run in their own session so a timeout kill stays
    confined; without a parent-death signal a SIGKILLed
    worker (crash recovery) orphans a running guest holding
    the workspace share. PR_SET_PDEATHSIG makes the kernel
    deliver SIGKILL to the guest when the parent exits.
    """
    def _set():
        try:
            import ctypes
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.prctl(1, 9)  # PR_SET_PDEATHSIG, SIGKILL
        except Exception:
            return
        if os.getppid() != parent_pid:
            os.kill(os.getpid(), 9)
    return _set


def _is_windows():
    return os.name == "nt"


def find_qemu_binary():
    """Locate qemu-system-x86_64 (env, PATH, known locations)."""
    env_bin = os.environ.get("CETI_QEMU_BIN")
    if env_bin:
        return env_bin if os.path.exists(env_bin) else None
    names = ["qemu-system-x86_64.exe"] if _is_windows() else [
        "qemu-system-x86_64"]
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    candidates = []
    if _is_windows():
        candidates += [
            r"C:\Program Files\qemu\qemu-system-x86_64.exe",
            r"C:\Program Files (x86)\qemu\qemu-system-x86_64.exe",
        ]
    else:
        candidates += [
            os.path.expanduser("~/workspace/qemu-x86/qemu-x86_64"),
            "/usr/bin/qemu-system-x86_64",
            "/usr/local/bin/qemu-system-x86_64",
        ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None


def detect_accel(binary):
    """Best accelerator for this host: WHPX (Windows), KVM
    (Linux with /dev/kvm), HVF (macOS), else TCG emulation."""
    cache_key = None
    if binary:
        try:
            st = os.stat(binary)
            cache_key = (binary, st.st_size, st.st_mtime_ns,
                         _is_windows(), sys.platform,
                         os.path.exists("/dev/kvm")
                         if sys.platform.startswith("linux")
                         else None)
        except OSError:
            cache_key = None
    if cache_key is not None:
        with _PROBE_LOCK:
            if cache_key in _ACCEL_CACHE:
                return _ACCEL_CACHE[cache_key]
    listed = []
    if binary:
        try:
            out = subprocess.run([binary, "-accel", "help"],
                                 capture_output=True, text=True,
                                 timeout=15)
            listed = [ln.strip().lower()
                      for ln in (out.stdout or "").splitlines()]
        except Exception:
            listed = []
    if _is_windows():
        accel = "whpx" if "whpx" in listed else "tcg"
    elif sys.platform.startswith("linux"):
        if "kvm" in listed and os.path.exists("/dev/kvm") and \
                os.access("/dev/kvm", os.R_OK | os.W_OK):
            accel = "kvm"
        else:
            accel = "tcg"
    elif sys.platform == "darwin":
        accel = "hvf" if "hvf" in listed else "tcg"
    else:
        accel = "tcg"
    if cache_key is not None:
        with _PROBE_LOCK:
            _ACCEL_CACHE[cache_key] = accel
    return accel


def guest_dir():
    env_dir = os.environ.get("CETI_QEMU_GUEST_DIR")
    if env_dir:
        return env_dir
    repo_data = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "data", "qemu-guest")
    if os.path.isdir(repo_data):
        return repo_data
    dev = os.path.expanduser("~/workspace/qemu-x86/guest/out")
    if os.path.isdir(dev):
        return dev
    return repo_data


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def _guest_sig(directory):
    """Cheap change signature for the guest image files."""
    parts = []
    for name in (GUEST_KERNEL, GUEST_INITRD, GUEST_MANIFEST):
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
            parts.append((name, st.st_size, st.st_mtime_ns,
                          st.st_ino))
        except OSError:
            parts.append((name, None))
    try:
        parts.append(("manifest_sha", _sha256_file(
            os.path.join(directory, GUEST_MANIFEST))))
    except OSError:
        parts.append(("manifest_sha", None))
    return tuple(parts)


def guest_status(directory=None):
    """{ready, dir, reason, manifest} — hashes verified against
    the build manifest so a tampered guest never boots.

    Verified results are cached under the files' stat
    signature; an unchanged image is not re-hashed per probe,
    and any change (rebuild, tamper, file appearing) misses
    the cache and verifies in full.
    """
    directory = directory or guest_dir()
    sig = _guest_sig(directory)
    with _PROBE_LOCK:
        cached = _GUEST_STATUS_CACHE.get(directory)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
    status = _guest_status_uncached(directory)
    with _PROBE_LOCK:
        _GUEST_STATUS_CACHE[directory] = (sig, status)
    return dict(status)


def _guest_status_uncached(directory):
    kernel = os.path.join(directory, GUEST_KERNEL)
    initrd = os.path.join(directory, GUEST_INITRD)
    manifest_path = os.path.join(directory, GUEST_MANIFEST)
    for path in (kernel, initrd, manifest_path):
        if not os.path.exists(path):
            return {"ready": False, "dir": directory,
                    "reason": "guest image incomplete: missing %s "
                              "(build with scripts/build_qemu_guest.py)"
                              % os.path.basename(path),
                    "manifest": None}
    try:
        with open(manifest_path) as f:
            manifest = json.load(f)
    except Exception as e:
        return {"ready": False, "dir": directory,
                "reason": "guest manifest unreadable: %s" % e,
                "manifest": None}
    if _sha256_file(kernel) != (manifest.get("kernel") or {}).get("sha256"):
        return {"ready": False, "dir": directory,
                "reason": "guest kernel hash mismatch vs manifest",
                "manifest": manifest}
    if _sha256_file(initrd) != (manifest.get("initramfs") or {}).get("sha256"):
        return {"ready": False, "dir": directory,
                "reason": "guest initramfs hash mismatch vs manifest",
                "manifest": manifest}
    return {"ready": True, "dir": directory, "reason": "guest verified",
            "manifest": manifest}


def probe_qemu():
    binary = find_qemu_binary()
    if not binary:
        return {"available": False, "binary": None, "accel": None,
                "guest": guest_status(),
                "reason": "qemu-system-x86_64 not found "
                          "(set CETI_QEMU_BIN or install QEMU)"}
    accel = detect_accel(binary)
    guest = guest_status()
    if not guest["ready"]:
        return {"available": False, "binary": binary, "accel": accel,
                "guest": guest, "reason": guest["reason"]}
    return {"available": True, "binary": binary, "accel": accel,
            "guest": guest,
            "reason": "qemu %s accel, guest verified" % accel}


def isolation_label(accel):
    return "qemu+%s" % (accel or "tcg")


class QemuGuest:
    """One warm guest VM bound to a workspace share."""

    def __init__(self, workspace, allow_network=False, mem_mb=None,
                 cpus=2, boot_timeout=420):
        self.workspace = os.path.abspath(workspace)
        self.allow_network = bool(allow_network)
        # The toolchain guest rootfs lives in RAM (initramfs);
        # 2 GiB leaves headroom for gcc/cmake working sets.
        # CETI_QEMU_MEM_MB overrides (e.g. smaller hosts).
        if mem_mb is None:
            mem_mb = int(os.environ.get("CETI_QEMU_MEM_MB", "2048"))
        self.mem_mb = int(mem_mb)
        self.cpus = int(cpus)
        self.boot_timeout = float(boot_timeout)
        self.proc = None
        self.control_dir = None
        self.accel = None
        self.boot_s = None
        self.label = "qemu+tcg"

    def _qemu_argv(self, binary, accel, gdir):
        argv = [
            binary,
            "-machine", "q35",
            "-accel", accel,
            "-m", str(self.mem_mb),
            "-smp", str(self.cpus),
            "-kernel", os.path.join(gdir, GUEST_KERNEL),
            "-initrd", os.path.join(gdir, GUEST_INITRD),
            "-append", "console=ttyS0 panic=-1",
            "-display", "none",
            "-serial", "file:%s" % os.path.join(
                self.control_dir, "serial.log"),
            "-no-reboot",
            "-fsdev", "local,id=ws,path=%s,security_model=none"
                      % self.workspace,
            "-device", "virtio-9p-pci,fsdev=ws,mount_tag=workspace",
            "-fsdev", "local,id=ctl,path=%s,security_model=none"
                      % self.control_dir,
            "-device", "virtio-9p-pci,fsdev=ctl,mount_tag=control",
        ]
        if self.allow_network:
            # rombar=0: the guest boots via -kernel (no BIOS
            # network boot), and minimal QEMU builds may lack
            # efi-virtio.rom; the option ROM is never used.
            # (Device form: -nic rejects the rombar property.)
            # restrict=on: plain slirp lets the guest reach host
            # loopback services via the 10.0.2.2 host alias
            # (verified: a guest TCP connect reached a host
            # listener). restrict isolates the guest from the
            # host while keeping NAT internet access, so a
            # network-permitted job gets the internet, not the
            # host's loopback services.
            argv += ["-netdev", "user,id=cetinet,restrict=on",
                     "-device",
                     "virtio-net-pci,netdev=cetinet,rombar=0"]
        else:
            argv += ["-nic", "none"]
        return argv

    def start(self, cancel_check=None):
        reap_unreaped()
        probe = probe_qemu()
        if not probe["available"]:
            raise RuntimeError("qemu sandbox unavailable: %s"
                               % probe["reason"])
        self.accel = probe["accel"]
        self.label = isolation_label(self.accel)
        self.control_dir = tempfile.mkdtemp(prefix="ceti-qemu-")
        argv = self._qemu_argv(probe["binary"], self.accel,
                               probe["guest"]["dir"])
        # QEMU's own stderr goes to a log in the control dir so
        # a boot failure is diagnosable (missing ROM, bad argv)
        # instead of a bare exit code.
        self._qemu_log = open(
            os.path.join(self.control_dir, "qemu.log"), "wb")
        kwargs = {"stdin": subprocess.DEVNULL,
                  "stdout": subprocess.DEVNULL,
                  "stderr": self._qemu_log}
        if _is_windows():
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
            if sys.platform.startswith("linux"):
                # The guest must not outlive a killed worker.
                kwargs["preexec_fn"] = _pdeathsig_preexec(os.getpid())
        started = time.time()
        self.proc = subprocess.Popen(argv, **kwargs)
        ready_path = os.path.join(self.control_dir, "ready")
        deadline = started + self.boot_timeout
        while time.time() < deadline:
            if cancel_check is not None and cancel_check():
                self._kill()
                self.proc = None
                raise GuestCancelled("cancelled during guest boot")
            if self.proc.poll() is not None:
                raise RuntimeError(
                    "qemu guest exited during boot (exit %s); "
                    "see qemu.log + serial log in %s"
                    % (self.proc.returncode, self.control_dir))
            if os.path.exists(ready_path):
                self.boot_s = round(time.time() - started, 2)
                return self
            time.sleep(0.1)
        self._kill()
        raise RuntimeError("qemu guest did not become ready in %.0fs"
                           % self.boot_timeout)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _kill(self):
        """Kill the guest process group and reap the child.

        Reaping is not optional: a killed-but-unwaited QEMU is
        a zombie holding its pid. SIGKILL guarantees death, so
        wait in a bounded loop (re-issuing the kill) until the
        child is reaped; a child that still cannot be reaped
        (uninterruptible sleep) is tracked for a later sweep
        instead of being silently dropped.
        """
        proc = self.proc
        if proc is None:
            return True
        if proc.poll() is not None:
            return True
        deadline = time.time() + 30
        while True:
            try:
                if _is_windows():
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True, timeout=15)
                else:
                    os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
                return True
            except Exception:
                if proc.poll() is not None:
                    return True
                if time.time() >= deadline:
                    _track_unreaped(proc)
                    return False

    def stop(self):
        if self.alive():
            try:
                self._request({"argv": ["__shutdown__"], "timeout": 5},
                              wait_s=6)
            except Exception:
                pass
        self._kill()
        self.proc = None
        log = getattr(self, "_qemu_log", None)
        if log is not None:
            try:
                log.close()
            except Exception:
                pass
            self._qemu_log = None
        if self.control_dir:
            shutil.rmtree(self.control_dir, ignore_errors=True)
            self.control_dir = None
        reap_unreaped()

    def _request(self, payload, wait_s, cancel_check=None):
        request_id = uuid.uuid4().hex
        payload = dict(payload)
        payload["id"] = request_id
        request_path = os.path.join(self.control_dir, "request.json")
        response_path = os.path.join(self.control_dir, "response.json")
        tmp_path = request_path + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(payload, f)
        os.replace(tmp_path, request_path)
        deadline = time.time() + wait_s
        while time.time() < deadline:
            if cancel_check is not None and cancel_check():
                # Kill the whole VM: the guest agent has no
                # interrupt channel, and a cancelled tool must
                # not keep running (or writing to the share)
                # after the operator interrupted it.
                self._kill()
                self.proc = None
                raise GuestCancelled("cancelled during guest execution")
            if not self.alive():
                raise RuntimeError("qemu guest died during execution")
            if os.path.exists(response_path):
                try:
                    with open(response_path) as f:
                        response = json.load(f)
                except Exception:
                    time.sleep(0.02)
                    continue
                if response.get("id") == request_id:
                    try:
                        os.unlink(response_path)
                    except OSError:
                        pass
                    return response
            time.sleep(0.02)
        return None

    def run(self, argv, cwd_rel=".", env=None, timeout=120,
            max_output=20000, cancel_check=None):
        """Execute argv in the guest; executor-shaped result."""
        started = time.time()
        try:
            if not self.alive():
                self.start(cancel_check=cancel_check)
            response = self._request(
                {"argv": [str(a) for a in argv], "cwd": cwd_rel or ".",
                 "env": env or {}, "timeout": float(timeout)},
                wait_s=float(timeout) + 30,
                cancel_check=cancel_check)
        except GuestCancelled:
            return {"ok": False, "exit_code": None, "stdout": "",
                    "stderr": "cancelled by operator; qemu guest "
                              "was killed",
                    "timed_out": False, "cancelled": True,
                    "isolation": self.label,
                    "duration_s": round(time.time() - started, 3),
                    "network": "user" if self.allow_network else "none",
                    "guest_boot_s": self.boot_s}
        duration = round(time.time() - started, 3)
        if response is None:
            # Guest unresponsive past its own timeout: kill the
            # whole VM (confined to the QEMU process group).
            self._kill()
            self.proc = None
            return {"ok": False, "exit_code": None, "stdout": "",
                    "stderr": "qemu guest timed out and was killed",
                    "timed_out": True, "cancelled": False,
                    "isolation": self.label, "duration_s": duration,
                    "network": "user" if self.allow_network else "none",
                    "guest_boot_s": self.boot_s}
        return {
            "ok": bool(response.get("ok")),
            "exit_code": response.get("exit_code"),
            "stdout": (response.get("stdout") or "")[:max_output],
            "stderr": (response.get("stderr") or "")[:max_output],
            "timed_out": bool(response.get("timed_out")),
            "cancelled": False,
            "isolation": self.label,
            "duration_s": response.get("duration_s", duration),
            "network": "user" if self.allow_network else "none",
            "guest_boot_s": self.boot_s}
