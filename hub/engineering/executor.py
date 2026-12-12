"""Isolated execution: workspaces, scrubbed subprocesses, snapshots.

Isolation honesty: when bubblewrap (``bwrap``) is present it is
used and labelled ``bubblewrap``; otherwise execution is a
``restricted_subprocess`` — confined cwd, scrubbed environment,
argv-only (shell=False), process-group kill on timeout/cancel,
output caps, POSIX rlimits where available. A restricted
subprocess is not an OS sandbox, so host-privileged and
destructive actions fail closed in ``policy.authorize`` when no
sandbox is available.
"""
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid

EXCLUDE_NAMES = {".git", "data", "models", "__pycache__", ".venv", "venv",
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
    _BWRAP_USABLE = False
    exe = shutil.which("bwrap")
    true_exe = shutil.which("true") or "/usr/bin/true"
    if exe and os.name != "nt" and os.path.exists(true_exe):
        try:
            r = subprocess.run(
                [exe, "--ro-bind", "/usr", "/usr", "--proc", "/proc",
                 "--dev", "/dev", "--unshare-net", "--", true_exe],
                shell=False, capture_output=True, text=True, timeout=15)
            _BWRAP_USABLE = r.returncode == 0
        except Exception:
            _BWRAP_USABLE = False
    return _BWRAP_USABLE


def isolation_label():
    return "bubblewrap" if bwrap_usable() else "restricted_subprocess"


def scrub_env(workspace=None, extra=None, path_dirs=None):
    env = {}
    for key in ENV_ALLOWLIST:
        if key in os.environ:
            env[key] = os.environ[key]
    env["HOME"] = str(workspace) if workspace else os.environ.get("HOME", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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


def resolve_exe(name, path_dirs=None):
    """Resolve an executable: job tool dirs first, then host PATH."""
    if os.path.isabs(str(name)):
        return str(name) if os.path.exists(str(name)) else None
    for directory in path_dirs or ():
        for candidate_name in (str(name), str(name) + ".exe"):
            candidate = os.path.join(str(directory), candidate_name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return shutil.which(str(name))


def _ignore(_dir, names):
    out = []
    for name in names:
        if name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIXES):
            out.append(name)
        elif name.startswith("identity") or name.endswith(".dat"):
            out.append(name)
    return out


def prepare_workspace(store, job_id, project_path=None):
    """Create the unique job workspace.

    With a project: a git worktree when the project is a git repo
    (and git is available), else a copy excluding .git/data/models/
    secrets/identity. Without: an empty workspace.
    """
    workspace = os.path.join(store.workspaces_dir, job_id, "workspace")
    os.makedirs(workspace, exist_ok=True)
    method = "empty"
    if project_path and os.path.isdir(str(project_path)):
        project = str(project_path)
        git_dir = os.path.join(project, ".git")
        if os.path.isdir(git_dir) and shutil.which("git"):
            target = os.path.join(store.workspaces_dir, job_id, "worktree")
            try:
                r = subprocess.run(
                    ["git", "-C", project, "worktree", "add", "--detach",
                     target, "HEAD"], shell=False, capture_output=True,
                    text=True, timeout=120)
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
        return _apply
    except Exception:
        return None


def run_argv(argv, cwd, timeout=120, max_output=20000, env_extra=None,
             cancel_check=None, allow_network=False, path_dirs=None):
    """Run one argv command, shell=False, confined cwd.

    Returns {ok, exit_code, stdout, stderr, timed_out, cancelled,
    isolation, duration_s}. Output is capped; the whole process
    group/tree is killed on timeout or cancellation. ``path_dirs``
    (job capability installs) take precedence over the host PATH.
    A missing executable returns ``missing_binary`` so the runtime
    can detect + install the capability and retry.
    """
    if not isinstance(argv, (list, tuple)) or not argv:
        raise ValueError("argv must be a non-empty list")
    argv = [str(a) for a in argv]
    cwd = os.path.abspath(str(cwd))
    if not os.path.isdir(cwd):
        raise ValueError("cwd is not a directory: %s" % cwd)
    exe = resolve_exe(argv[0], path_dirs)
    if not exe or not os.path.exists(exe):
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "%s not installed or not on PATH" % argv[0],
                "missing_binary": os.path.basename(argv[0]),
                "timed_out": False, "cancelled": False,
                "isolation": isolation_label(), "duration_s": 0.0}
    argv[0] = exe
    label = "restricted_subprocess"
    run_argv_list = list(argv)
    bwrap = shutil.which("bwrap") if bwrap_usable() else None
    if bwrap and os.name != "nt":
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
        preexec = _rlimits()
        if preexec is not None:
            kwargs["preexec_fn"] = preexec
    started = time.time()
    proc = subprocess.Popen(run_argv_list, **kwargs)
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
    duration = time.time() - started
    return {"ok": proc.returncode == 0 and not timed_out and not cancelled,
            "exit_code": proc.returncode,
            "stdout": (stdout or "")[:max_output],
            "stderr": (stderr or "")[:max_output],
            "timed_out": timed_out, "cancelled": cancelled,
            "isolation": label, "duration_s": round(duration, 3)}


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
