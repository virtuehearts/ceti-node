"""Isolated execution: workspaces, scrubbed subprocesses, snapshots.

Isolation honesty: the label always names what was probed and
enforced. On Linux with a working Landlock LSM, execution runs
under Landlock filesystem confinement + a private network
namespace + a seccomp filter (``landlock+netns+seccomp``; see
``sandbox.py``). Bubblewrap is used only when Landlock is
unavailable but bwrap genuinely runs. Otherwise execution is a
``restricted_subprocess`` — confined cwd, scrubbed environment,
argv-only (shell=False), process-group kill on timeout/cancel,
output caps, POSIX rlimits where available. A restricted
subprocess is not an OS sandbox, so isolation-requiring actions
fail closed in ``policy.authorize`` when no genuine sandbox is
available, and ``run_argv(require_isolation=True)`` refuses to
execute at all.
"""
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid

from . import sandbox as _sandbox

EXCLUDE_NAMES = {".git", "models", "__pycache__", ".venv", "venv",
                 "node_modules", "identity.dat", ".env", "ssh_keys"}
EXCLUDE_SUFFIXES = (".pem", ".key", ".gguf", ".pyc")
ENV_ALLOWLIST = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
                 "ANDROID_HOME", "ANDROID_SDK_ROOT", "LANG", "LC_ALL",
                 "USERPROFILE", "APPDATA", "LOCALAPPDATA")


_BWRAP_USABLE = None


def bwrap_usable():
    """True only when bubblewrap actually runs here (probed once).

    Presence is not proof: sandboxed hosts can ship bwrap while
    namespace setup fails, and labelling that "bubblewrap" would
    be a false isolation claim.
    """
    global _BWRAP_USABLE
    if _BWRAP_USABLE is not None:
        return _BWRAP_USABLE
    _BWRAP_USABLE = bool(
        _sandbox.probe_isolation()["bubblewrap"]["available"])
    return _BWRAP_USABLE


def isolation_label(backend=None):
    """Composed isolation label from real enforcement probes.

    Examples: ``landlock+netns+seccomp``, ``landlock+netns``,
    ``bubblewrap``, ``qemu+whpx``, ``qemu+tcg``,
    ``restricted_subprocess``. Never claims a mechanism whose
    probe failed. Reflects the backend executions will use;
    ``backend="host"`` reports the host-mechanism label even
    when auto execution would use the QEMU guest.
    """
    if selected_backend(backend) == "qemu":
        from . import qemu_sandbox as _qemu
        return _qemu.isolation_label(_qemu.probe_qemu()["accel"])
    probe = _sandbox.probe_isolation()
    if backend is not None:
        return probe.get("host_label") or probe["label"]
    return probe["label"]


def isolation_is_genuine():
    """True when this host provides genuine OS isolation."""
    return bool(_sandbox.probe_isolation()["genuine"])


# Host package managers modify the host by design and cannot run
# inside a filesystem sandbox. Their argv is fixed by the harness
# and policy gates them behind operator enablement + a consumed
# approval, so the executor runs them as restricted_subprocess
# (honestly labelled) instead of Landlock.
_HOST_PACKAGE_MANAGERS = {"apt-get", "apt", "winget", "brew", "dnf",
                          "yum", "pacman", "apk", "zypper"}

# adb talks to its own server over loopback. The network
# namespace (with loopback up) still isolates it from the host
# and the internet, so the seccomp socket block is lifted for
# adb only; Landlock + netns + hardening syscalls stay on.
_LOCAL_IPC_TOOLS = {"adb"}


def _tools_root_for(path):
    """Job tools root (``.../tools``) containing ``path``, or None."""
    parts = os.path.abspath(str(path)).split(os.sep)
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] == "tools":
            return os.sep.join(parts[:i + 1]) or os.sep
    return None


def _sandbox_extra_dirs(argv, exe, cwd, path_dirs):
    """extra_ro/extra_rw grants beyond workspace + system dirs.

    Job tool roots are writable (venv creation and pip installs
    write there; they are job-scoped). A git worktree's real
    gitdir/commondir are writable so git works in worktree
    workspaces. The executable's own directories are read-only
    so interpreters installed outside /usr still load.
    """
    extra_ro, extra_rw = [], []
    seen_rw = set()

    def _add_rw(path):
        if path and os.path.isdir(str(path)):
            apath = os.path.abspath(str(path))
            if apath not in seen_rw:
                seen_rw.add(apath)
                extra_rw.append(apath)

    sibling_tools = os.path.join(os.path.dirname(cwd), "tools")
    _add_rw(sibling_tools)
    for directory in path_dirs or ():
        _add_rw(_tools_root_for(directory))
    for token in argv or ():
        if os.path.isabs(str(token)):
            _add_rw(_tools_root_for(token))
    git_marker = os.path.join(cwd, ".git")
    if os.path.isfile(git_marker):
        try:
            with open(git_marker, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("gitdir:"):
                        gitdir = line.split(":", 1)[1].strip()
                        if not os.path.isabs(gitdir):
                            gitdir = os.path.join(cwd, gitdir)
                        _add_rw(gitdir)
                        commondir_file = os.path.join(gitdir, "commondir")
                        if os.path.isfile(commondir_file):
                            with open(commondir_file,
                                      encoding="utf-8") as cf:
                                common = cf.read().strip()
                            if not os.path.isabs(common):
                                common = os.path.join(gitdir, common)
                            _add_rw(common)
        except OSError:
            pass
    if exe:
        exe_real = os.path.realpath(str(exe))
        for candidate in (os.path.dirname(exe_real),
                          os.path.dirname(os.path.dirname(exe_real))):
            if candidate and os.path.isdir(candidate) and \
                    candidate not in extra_ro:
                extra_ro.append(candidate)
    return extra_ro, extra_rw


def scrub_env(workspace=None, extra=None, path_dirs=None):
    env = {}
    for key in ENV_ALLOWLIST:
        if key in os.environ:
            env[key] = os.environ[key]
    env["HOME"] = str(workspace) if workspace else os.environ.get("HOME", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if workspace:
        # Temp files stay inside the workspace: the sandbox does
        # not grant /tmp, and temp data is job data.
        tmp_dir = os.path.join(str(workspace), ".tmp")
        env["TMPDIR"] = tmp_dir
        env["TMP"] = tmp_dir
        env["TEMP"] = tmp_dir
    if path_dirs:
        # Job tool directories (capability installs, venv) take
        # precedence over the host PATH for this job only.
        dirs = [str(d) for d in path_dirs if d]
        host_path = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(dirs + ([host_path] if host_path else []))
    for key, value in (extra or {}).items():
        upper = key.upper()
        if any(tok in upper for tok in ("KEY", "TOKEN", "SECRET",
                                        "PASSWORD", "CREDENTIAL", "AUTH")):
            continue
        env[key] = str(value)
    return env


# Bare-name aliases models commonly emit for interpreters whose
# canonical name differs on this host (python -> python3). Alias
# resolution only applies when the literal name does not resolve;
# it never overrides an installed binary.
BINARY_ALIASES = {"python": "python3", "pip": "pip3"}


def resolve_exe(name, path_dirs=None):
    """Resolve an executable: job tool dirs first, then host PATH,
    then a bare-name alias (python -> python3)."""
    if os.path.isabs(str(name)):
        return str(name) if os.path.exists(str(name)) else None
    for directory in path_dirs or ():
        for candidate_name in (str(name), str(name) + ".exe"):
            candidate = os.path.join(str(directory), candidate_name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    found = shutil.which(str(name))
    if found:
        return found
    alias = BINARY_ALIASES.get(os.path.basename(str(name)).lower())
    if alias and alias != str(name):
        for directory in path_dirs or ():
            candidate = os.path.join(str(directory), alias)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return shutil.which(alias)
    return None


def _ignore(_dir, names):
    out = []
    for name in names:
        if name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIXES):
            out.append(name)
        elif name.startswith("identity") or name.endswith(".dat"):
            out.append(name)
    return out


def _ignore_keep_git(_dir, names):
    out = []
    for name in names:
        if name == ".git":
            continue
        if name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIXES):
            out.append(name)
        elif name.startswith("identity") or name.endswith(".dat"):
            out.append(name)
    return out


def _dir_size_capped(path, cap):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
            if total > cap:
                return total
    return total


def prepare_workspace(store, job_id, project_path=None):
    """Create the unique job workspace.

    With a project: a self-contained copy including .git when
    the project is a git repo with a modest .git (a linked
    worktree's gitdir points at a host absolute path that
    sandboxed execution cannot reach), a git worktree for
    large repositories, else a copy excluding
    models/secrets/identity. Without: an empty workspace.
    """
    workspace = os.path.join(store.workspaces_dir, job_id, "workspace")
    os.makedirs(workspace, exist_ok=True)
    method = "empty"
    if project_path and os.path.isdir(str(project_path)):
        project = str(project_path)
        git_dir = os.path.join(project, ".git")
        if os.path.isdir(git_dir) and _dir_size_capped(
                git_dir, 512 * 1024 * 1024) <= 512 * 1024 * 1024:
            shutil.copytree(project, workspace, dirs_exist_ok=True,
                            ignore=_ignore_keep_git)
            method = "copy_git"
        elif os.path.isdir(git_dir) and shutil.which("git"):
            target = os.path.join(store.workspaces_dir, job_id, "worktree")
            if os.path.isdir(target) and os.path.exists(
                    os.path.join(target, ".git")):
                # Prep retry after a crash: the worktree from
                # the interrupted prep is intact; reuse it
                # instead of re-adding (which would fail and
                # fall back to a full copy).
                workspace = target
                method = "git_worktree"
            if method == "empty":
                try:
                    r = subprocess.run(
                        ["git", "-C", project, "worktree", "add",
                         "--detach", target, "HEAD"], shell=False,
                        capture_output=True, text=True, timeout=120)
                    if r.returncode == 0 and os.path.isdir(target):
                        workspace = target
                        method = "git_worktree"
                except Exception:
                    method = "empty"
        if method == "empty":
            shutil.copytree(project, workspace, dirs_exist_ok=True,
                            ignore=_ignore)
            method = "copy"
    os.makedirs(os.path.join(workspace, "artifacts"), exist_ok=True)
    store.add_event(job_id, "workspace_prepared", method,
                    data={"workspace": workspace, "method": method})
    return workspace, method


def job_object_limits():
    """Windows Job Object limits for model-code subprocesses.

    Resource containment only (kill-on-close tree reaping, active
    process cap, per-process memory cap, job CPU-time cap). A Job
    Object does NOT confine the filesystem or the network, so it
    never makes isolation "genuine": the label stays
    restricted_subprocess and isolation-required tools still fail
    closed on Windows.
    """
    return {"kill_on_close": True, "active_process_limit": 64,
            "process_memory_limit_mb": 2048, "job_time_limit_s": 3600}


_JOB_HANDLES = {}


def _apply_job_object(proc):
    """Assign ``proc`` to a Windows Job Object. Returns True when
    the assignment succeeded. No-op (False) off Windows or on any
    API failure — callers must not treat False as isolation."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]

        class _IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount",
                "OtherOperationCount", "ReadTransferCount",
                "WriteTransferCount", "OtherTransferCount")]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]

        limits = job_object_limits()
        info = _ExtendedLimit()
        # JOB_OBJECT_LIMIT_JOB_TIME | ACTIVE_PROCESS |
        # PROCESS_MEMORY | KILL_ON_JOB_CLOSE
        info.BasicLimitInformation.LimitFlags = 0x4 | 0x8 | 0x100 | 0x2000
        info.BasicLimitInformation.PerJobUserTimeLimit = int(
            limits["job_time_limit_s"]) * 10_000_000
        info.BasicLimitInformation.ActiveProcessLimit = int(
            limits["active_process_limit"])
        info.ProcessMemoryLimit = int(
            limits["process_memory_limit_mb"]) * 1024 * 1024

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p,
                                              wintypes.LPCWSTR]
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return False
        # JobObjectExtendedLimitInformation = 9
        if not kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return False
        kernel32.OpenProcess.restype = wintypes.HANDLE
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        handle = kernel32.OpenProcess(0x0100 | 0x0001, False, proc.pid)
        if not handle:
            kernel32.CloseHandle(job)
            return False
        assigned = bool(kernel32.AssignProcessToJobObject(job, handle))
        kernel32.CloseHandle(handle)
        if not assigned:
            kernel32.CloseHandle(job)
            return False
        _JOB_HANDLES[proc.pid] = job
        return True
    except Exception:
        return False


def _release_job_object(proc):
    """Close the job handle; KILL_ON_JOB_CLOSE reaps any child
    processes the main process left behind."""
    job = _JOB_HANDLES.pop(getattr(proc, "pid", None), None)
    if job is None:
        return
    try:
        import ctypes
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job)
    except Exception:
        pass


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _rlimits():
    try:
        import resource

        def _apply():
            resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
            resource.setrlimit(resource.RLIMIT_FSIZE,
                               (256 * 1024 * 1024, 256 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (512, 512))
            # Fork-bomb + memory-bomb containment for non-root
            # hosts (root bypasses NPROC; timeout + process-group
            # kill remain the guard there).
            try:
                resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))
            except (ValueError, OSError):
                pass
            try:
                resource.setrlimit(resource.RLIMIT_AS,
                                   (8 * 1024 ** 3, 8 * 1024 ** 3))
            except (ValueError, OSError):
                pass
        return _apply
    except Exception:
        return None


_QEMU_GUESTS = {}


def selected_backend(backend=None):
    """Resolve the sandbox backend for one execution.

    ``backend`` explicit wins; else CETI_SANDBOX env
    (auto|landlock|qemu|restricted|host); auto prefers Landlock
    genuine isolation, then QEMU, then restricted subprocess.

    ``host`` is the explicit host-execution backend for harness
    operations on host-platform binaries (capability detection /
    install / probe, fixed-argv diagnostics, git): those tools
    live in the host job tools directory and talk to host
    devices, so they cannot run inside the QEMU guest at all.
    Host execution still applies Landlock/bubblewrap confinement
    when the host provides it, else restricted subprocess; it
    never routes to the guest. Untrusted model code never uses
    it — code execution stays on the auto backend.
    """
    choice = str(backend or os.environ.get("CETI_SANDBOX") or "auto").lower()
    if choice in ("landlock", "qemu", "restricted", "host"):
        return choice
    probe = _sandbox.probe_isolation()
    label = str(probe.get("label") or "")
    if probe["genuine"] and (label.startswith("landlock")
                             or label == "bubblewrap"):
        return "landlock"
    from . import qemu_sandbox as _qemu
    if _qemu.probe_qemu()["available"]:
        return "qemu"
    return "restricted"


def _guest_path(value, cwd, share):
    """Map one host path inside the share to its guest form.

    The guest sees the share mounted as its workspace root and
    runs with cwd_rel as its working directory, so a host
    absolute path inside the share becomes the equivalent path
    relative to cwd. Returns None when value is not a host path
    inside the share.
    """
    if not os.path.isabs(value):
        return None
    try:
        inside = os.path.commonpath([value, share]) == share
    except ValueError:
        return None
    if not inside:
        return None
    return os.path.relpath(value, cwd)


def _guest_arg(arg, cwd, share):
    """Rewrite one non-executable argv element for the guest.

    Tool handlers pass host absolute paths as arguments
    (run_python's script path, run_tests' -s directory,
    compileall's workspace). The guest has no such paths, so
    any element that is a path inside the share — bare, or as
    the value of a --flag=value element — becomes cwd-relative.
    A share path embedded in a longer string (a shell command
    line) is replaced by the equivalent relative prefix.
    """
    mapped = _guest_path(arg, cwd, share)
    if mapped is not None:
        return mapped
    if "=" in arg:
        head, _, tail = arg.partition("=")
        mapped = _guest_path(tail, cwd, share)
        if mapped is not None:
            return head + "=" + mapped
    if share in arg:
        prefix = os.path.relpath(share, cwd)
        arg = arg.replace(share + os.sep,
                          "" if prefix == "." else prefix + os.sep)
        arg = arg.replace(share, prefix)
    return arg


def _guest_argv(argv, cwd, share):
    """Rewrite argv for the QEMU guest.

    Callers resolve executables against the HOST (shell_argv
    returns /usr/bin/bash); the guest resolves against its own
    PATH and Alpine keeps bash at /bin/bash, so a host absolute
    path must become a bare name. Paths inside the shared
    workspace tree become cwd-relative so built binaries
    (./hello) still run — in argv[0] and in every later
    element, since handlers pass script and directory paths
    as arguments (a guest told to run /home/.../calc.py
    fails with ENOENT even though the file is in the share).
    """
    argv = list(argv)
    exe = argv[0]
    if os.path.isabs(exe):
        mapped = _guest_path(exe, cwd, share)
        if mapped is not None:
            argv[0] = mapped if mapped.startswith(".") \
                else "./" + mapped
        else:
            argv[0] = os.path.basename(exe)
    argv[1:] = [_guest_arg(a, cwd, share) for a in argv[1:]]
    return argv


def _guest_env(env, cwd, share):
    """Rewrite share paths in guest env values (e.g. PYTHONPATH)."""
    out = {}
    for key, value in env.items():
        parts = []
        for part in str(value).split(os.pathsep):
            mapped = _guest_path(part, cwd, share)
            parts.append(mapped if mapped is not None else part)
        out[key] = os.pathsep.join(parts)
    return out


def _run_argv_qemu(argv, cwd, timeout, max_output, env_extra,
                   allow_network, require_isolation,
                   cancel_check=None):
    from . import qemu_sandbox as _qemu
    probe = _qemu.probe_qemu()
    if not probe["available"]:
        error = "isolation unavailable: qemu sandbox: %s" % probe["reason"]
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": error, "error": error,
                "sandbox_error": probe["reason"],
                "timed_out": False, "cancelled": False,
                "isolation": "restricted_subprocess", "duration_s": 0.0}
    # Guest share root: the cwd of the first call for a workspace
    # tree; later calls inside that tree reuse the warm guest.
    share = None
    for (root, _net) in list(_QEMU_GUESTS):
        if os.path.commonpath([cwd, root]) == root:
            share = root
            break
    if share is None:
        share = cwd
    key = (share, bool(allow_network))
    guest = _QEMU_GUESTS.get(key)
    if guest is None or not guest.alive():
        if guest is not None:
            # Reap + clean up the dead guest (control dir, log
            # handle, child process) before replacing it; a
            # bare discard leaked all three.
            try:
                guest.stop()
            except Exception:
                pass
        guest = _qemu.QemuGuest(share, allow_network=allow_network)
        _QEMU_GUESTS[key] = guest
    cwd_rel = os.path.relpath(cwd, share)
    env = {}
    for k, v in (env_extra or {}).items():
        env[str(k)] = str(v)
    env = _guest_env(env, cwd, share)
    # Same temp/home semantics as the host path (scrub_env):
    # temp files stay inside the workspace share, not the guest
    # rootfs /tmp. The share is mounted at /workspace in the
    # guest; cwd_rel locates this job's directory inside it.
    guest_cwd = "/workspace" if cwd_rel == "." else \
        "/workspace/" + cwd_rel.replace(os.sep, "/")
    os.makedirs(os.path.join(cwd, ".tmp"), exist_ok=True)
    for key in ("TMPDIR", "TMP", "TEMP"):
        env.setdefault(key, guest_cwd + "/.tmp")
    env.setdefault("HOME", guest_cwd)
    argv = _guest_argv(argv, cwd, share)
    try:
        result = guest.run(argv, cwd_rel=cwd_rel, env=env,
                           timeout=timeout, max_output=max_output,
                           cancel_check=cancel_check)
        if not result.get("ok") \
                and result.get("exit_code") is None \
                and "No such file or directory" in (
                    result.get("stderr") or ""):
            # Exec failure in the guest: surface the same
            # missing-binary contract as the host path (stderr
            # wording + missing_binary + alias hint) so the
            # runtime's capability recovery engages identically
            # on either backend.
            missing = os.path.basename(argv[0])
            hint = ""
            alias = BINARY_ALIASES.get(missing.lower())
            if alias:
                hint = " (try %s)" % alias
            result["missing_binary"] = missing
            result["stderr"] = "%s not installed or not on PATH%s" % (
                argv[0], hint)
        if result.get("cancelled") or result.get("timed_out"):
            # The guest was killed; drop it from the warm cache
            # so the next call boots a fresh VM instead of
            # reusing a dead control channel.
            _QEMU_GUESTS.pop(key, None)
        return result
    except Exception as e:
        error = "isolation unavailable: qemu guest failed: %s" % e
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": error, "error": error,
                "sandbox_error": str(e),
                "timed_out": False, "cancelled": False,
                "isolation": guest.label, "duration_s": 0.0}


def stop_qemu_guests():
    for guest in list(_QEMU_GUESTS.values()):
        try:
            guest.stop()
        except Exception:
            pass
    _QEMU_GUESTS.clear()
    try:
        from . import qemu_sandbox as _qemu
        _qemu.reap_unreaped()
    except Exception:
        pass


# Guests are started in their own session so a timeout kill
# stays confined; without an exit hook they would outlive the
# host process as orphans burning CPU. Stop them at exit.
import atexit as _atexit
_atexit.register(stop_qemu_guests)


def run_argv(argv, cwd, timeout=120, max_output=20000, env_extra=None,
             cancel_check=None, allow_network=False, path_dirs=None,
             require_isolation=False, backend=None):
    """Run one argv command, shell=False, confined cwd.

    Returns {ok, exit_code, stdout, stderr, timed_out, cancelled,
    isolation, duration_s}. Output is capped; the whole process
    group/tree is killed on timeout or cancellation. ``path_dirs``
    (job capability installs) take precedence over the host PATH.
    A missing executable returns ``missing_binary`` so the runtime
    can detect + install the capability and retry.

    When Landlock is available the child runs sandboxed
    (Landlock + network namespace + seccomp); with
    ``allow_network=True`` the network mechanisms are skipped but
    Landlock filesystem confinement stays. With
    ``require_isolation=True`` and no genuine isolation available,
    nothing executes: the result carries ``error`` =
    "isolation unavailable: <reason>".
    """
    if not isinstance(argv, (list, tuple)) or not argv:
        raise ValueError("argv must be a non-empty list")
    argv = [str(a) for a in argv]
    cwd = os.path.abspath(str(cwd))
    if not os.path.isdir(cwd):
        raise ValueError("cwd is not a directory: %s" % cwd)
    if selected_backend(backend) == "qemu":
        # The guest resolves executables against its own PATH;
        # host path_dirs (capability installs) do not exist in
        # the guest and are ignored here.
        return _run_argv_qemu(argv, cwd, timeout, max_output,
                              env_extra, allow_network,
                              require_isolation,
                              cancel_check=cancel_check)
    exe = resolve_exe(argv[0], path_dirs)
    if not exe or not os.path.exists(exe):
        hint = ""
        alias = BINARY_ALIASES.get(os.path.basename(argv[0]).lower())
        if alias:
            hint = " (try %s)" % alias
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "%s not installed or not on PATH%s"
                          % (argv[0], hint),
                "missing_binary": os.path.basename(argv[0]),
                "timed_out": False, "cancelled": False,
                "isolation": isolation_label(backend),
                "duration_s": 0.0}
    argv[0] = exe
    os.makedirs(os.path.join(cwd, ".tmp"), exist_ok=True)
    probe = _sandbox.probe_isolation()
    landlock_ok = bool(probe["landlock"]["available"])
    bwrap_ok = bool(probe["bubblewrap"]["available"]) and os.name != "nt"
    exe_name = os.path.basename(str(exe)).lower()
    host_package_manager = exe_name in _HOST_PACKAGE_MANAGERS
    fs_isolated = (landlock_ok or bwrap_ok) and not host_package_manager
    # Genuine for THIS host execution means host mechanisms only:
    # probe["genuine"] may be True via the QEMU backend, which
    # says nothing about a host subprocess. Counting it here
    # would let require_isolation pass on an unsandboxed host
    # run whenever a guest image happens to be available.
    host_genuine = bool(
        (landlock_ok and (probe["netns"]["available"]
                          or probe["seccomp"]["available"]))
        or bwrap_ok)
    genuine = host_genuine and not host_package_manager
    if require_isolation:
        satisfied = fs_isolated if allow_network else genuine
        if not satisfied:
            reasons = "; ".join(
                "%s: %s" % (name, probe[name]["reason"])
                for name in ("landlock", "netns", "seccomp", "bubblewrap")
                if not probe[name]["available"])
            if host_package_manager:
                reasons = ("host package managers run outside the "
                           "filesystem sandbox by design")
            error = "isolation unavailable: %s" % (reasons or "no sandbox")
            return {"ok": False, "exit_code": None, "stdout": "",
                    "stderr": error, "error": error,
                    "timed_out": False, "cancelled": False,
                    "isolation": "restricted_subprocess",
                    "duration_s": 0.0}
    label = "restricted_subprocess"
    run_argv_list = list(argv)
    sandbox_fn = None
    if landlock_ok and not host_package_manager and os.name != "nt":
        extra_ro, extra_rw = _sandbox_extra_dirs(argv, exe, cwd, path_dirs)
        try:
            sandbox_fn = _sandbox.sandbox_preexec(
                cwd, path_dirs=path_dirs or (),
                allow_network=allow_network, extra_ro=extra_ro,
                extra_rw=extra_rw,
                seccomp_network=exe_name not in _LOCAL_IPC_TOOLS)
            label = ("landlock (network allowed)" if allow_network
                     else probe["label"])
        except _sandbox.SandboxUnavailable as e:
            sandbox_fn = None
            if require_isolation:
                error = "isolation unavailable: %s" % e
                return {"ok": False, "exit_code": None, "stdout": "",
                        "stderr": error, "error": error,
                        "timed_out": False, "cancelled": False,
                        "isolation": "restricted_subprocess",
                        "duration_s": 0.0}
    if sandbox_fn is None and bwrap_ok and not host_package_manager:
        bwrap = shutil.which("bwrap")
        label = "bubblewrap"
        wrapped = [bwrap, "--ro-bind", "/usr", "/usr",
                   "--ro-bind", "/lib", "/lib",
                   "--ro-bind", "/lib64", "/lib64",
                   "--bind", cwd, cwd, "--chdir", cwd,
                   "--proc", "/proc", "--dev", "/dev",
                   "--tmpfs", "/tmp"]
        # Job tool directories (capability installs) are bound
        # read-only so installed binaries run inside the sandbox.
        for directory in path_dirs or ():
            directory = os.path.abspath(str(directory))
            if os.path.isdir(directory) and \
                    os.path.commonpath([directory, cwd]) != cwd:
                wrapped += ["--ro-bind", directory, directory]
        if not allow_network:
            wrapped.append("--unshare-net")
        wrapped += ["--die-with-parent", "--"] + argv
        run_argv_list = wrapped
    kwargs = {"cwd": cwd, "shell": False,
              "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
              "stdin": subprocess.DEVNULL,
              "text": True, "errors": "replace",
              "env": scrub_env(cwd, env_extra, path_dirs=path_dirs)}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
        rlimits_fn = _rlimits()
        if sandbox_fn is not None or rlimits_fn is not None:
            def _preexec(_sandbox_fn=sandbox_fn, _rlimits_fn=rlimits_fn):
                if _sandbox_fn is not None:
                    _sandbox_fn()
                if _rlimits_fn is not None:
                    _rlimits_fn()
            kwargs["preexec_fn"] = _preexec
    started = time.time()
    proc = subprocess.Popen(run_argv_list, **kwargs)
    job_object = _apply_job_object(proc) if os.name == "nt" else False
    timed_out = False
    cancelled = False
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    _kill_tree(proc)
                    stdout, stderr = proc.communicate(timeout=10)
                    break
                if time.time() - started > float(timeout):
                    timed_out = True
                    _kill_tree(proc)
                    stdout, stderr = proc.communicate(timeout=10)
                    break
    except Exception:
        _kill_tree(proc)
        raise
    finally:
        _release_job_object(proc)
    duration = time.time() - started
    result = {"ok": proc.returncode == 0 and not timed_out and not cancelled,
              "exit_code": proc.returncode,
              "stdout": (stdout or "")[:max_output],
              "stderr": (stderr or "")[:max_output],
              "timed_out": timed_out, "cancelled": cancelled,
              "isolation": label, "duration_s": round(duration, 3)}
    if os.name == "nt":
        # Resource containment status only; never an isolation
        # claim (see job_object_limits).
        result["job_object"] = job_object
    if sandbox_fn is not None and \
            proc.returncode == _sandbox.SANDBOX_EXIT_CODE and \
            _sandbox.SANDBOX_FAIL_MARKER in (stderr or ""):
        # The child refused to exec unsandboxed (fail closed in
        # preexec). Surface it as an isolation failure, never as
        # a program result.
        detail = (stderr or "").split(_sandbox.SANDBOX_FAIL_MARKER, 1)[-1]
        detail = detail.strip().splitlines()[0] if detail.strip() else ""
        result["ok"] = False
        result["sandbox_error"] = detail or "sandbox setup failed"
        result["error"] = "isolation unavailable: %s" % result["sandbox_error"]
    return result


def shell_argv(command, shell_kind, path_dirs=None):
    """Argv for a shell command, or None when the host lacks it."""
    kind = str(shell_kind or "").lower()
    if kind == "bash":
        exe = resolve_exe("bash", path_dirs)
        return [exe, "-lc", str(command)] if exe else None
    if kind == "powershell":
        exe = resolve_exe("powershell", path_dirs) or \
            resolve_exe("pwsh", path_dirs)
        return [exe, "-NoProfile", "-Command", str(command)] if exe else None
    if kind == "cmd":
        if os.name != "nt":
            return None
        exe = resolve_exe("cmd", path_dirs)
        return [exe, "/c", str(command)] if exe else None
    raise ValueError("shell_kind must be bash, powershell, or cmd")


def snapshot_files(store, job_id, workspace, paths, step=0, task_id=""):
    """Copy affected files into checkpoints/ before a mutation."""
    checkpoint_id = uuid.uuid4().hex
    dest_root = os.path.join(store.checkpoints_dir, job_id, checkpoint_id)
    snapshot = {}
    for rel in paths or []:
        try:
            from . import policy as _policy
            full = _policy.confined_path(workspace, rel)
        except ValueError:
            continue
        if os.path.isfile(full):
            dest = os.path.join(dest_root, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(full, dest)
            with open(full, "rb") as f:
                snapshot[rel] = hashlib.sha256(f.read()).hexdigest()
        else:
            snapshot[rel] = None
    store.add_checkpoint(job_id, step, state={"snapshot_id": checkpoint_id},
                         snapshot=snapshot, task_id=task_id)
    return checkpoint_id, snapshot


def python_exe():
    return sys.executable or "python3"


def python_exe_for(tools_dir=None):
    """Job venv python when a venv exists, else the host python."""
    if tools_dir:
        venv = os.path.join(str(tools_dir), "venv")
        candidate = os.path.join(
            venv, "Scripts" if os.name == "nt" else "bin",
            "python.exe" if os.name == "nt" else "python")
        if os.path.isfile(candidate):
            return candidate
    return python_exe()
