"""Shell/execution tools: argv + workspace console, confined, capped.

Every execution runs with the job workspace as cwd, a scrubbed
environment, and the job's tool directories (capability installs,
venv) first on PATH — so a tool the harness installed for this job
is the tool that runs. ``run_command`` is argv-first;
``run_console`` is the workspace shell (pipes, redirects, globs)
under the same executor confinement.
"""
import os
import re
import sys

from .. import executor as _executor
from .. import policy as _policy

DEVICE_CHECKS = {
    "cpu": ["cat", "/proc/cpuinfo"],
    "memory": ["cat", "/proc/meminfo"],
    "build": ["getprop", "ro.build.display.id"],
    "partitions": ["cat", "/proc/partitions"],
    "kernel": ["uname", "-a"],
    "mounts": ["cat", "/proc/mounts"],
}
SERIAL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _run(ctx, argv, timeout=120, allow_network=False,
         code_execution=False, backend=None):
    # Defense in depth: policy already fail-closed at authorize()
    # time; the executor re-checks at execution time so isolation
    # vanishing between the two still fails closed. The operator's
    # allow_unsandboxed_execution profile flag (plus the fresh
    # approval policy required) is the only way through.
    require = bool(code_execution) and not getattr(
        getattr(ctx, "profile", None),
        "allow_unsandboxed_execution", False)
    result = _executor.run_argv(
        argv, ctx.workspace, timeout=timeout,
        cancel_check=ctx.cancel_check, allow_network=allow_network,
        path_dirs=getattr(ctx, "path_dirs", None),
        require_isolation=require, backend=backend)
    result["stdout"] = _policy.redact_text(result.get("stdout", ""))
    result["stderr"] = _policy.redact_text(result.get("stderr", ""))
    return result


def _python(ctx):
    return _executor.python_exe_for(getattr(ctx, "tools_dir", None))


def run_python(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 60), 600))
    if args.get("path"):
        full = _policy.confined_path(ctx.workspace, args["path"],
                                     must_exist=True)
        argv = [_python(ctx), "-I", full]
        argv += [str(a) for a in args.get("argv") or []]
        return _run(ctx, argv, timeout=timeout, code_execution=True)
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("run_python needs path or code")
    tmp_dir = os.path.join(ctx.workspace, ".eng-tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    script = os.path.join(tmp_dir, "snippet.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(code)
    return _run(ctx, [_python(ctx), "-I", script], timeout=timeout,
                code_execution=True)


def run_tests(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 300), 1800))
    target = args.get("path") or "tests"
    full = _policy.confined_path(ctx.workspace, target)
    python = _python(ctx)
    if os.path.isfile(full):
        start_dir = os.path.dirname(full)
        argv = [python, "-m", "unittest", "discover",
                "-s", start_dir, "-p", os.path.basename(full), "-v"]
    elif os.path.isdir(full):
        argv = [python, "-m", "unittest", "discover",
                "-s", full, "-v"]
    else:
        # No such target: try the conventional test directories
        # before falling back to workspace-root discovery (which
        # misses non-package test dirs and reports a misleading
        # "Ran 0 tests").
        argv = None
        for candidate in ("tests", "tests_visible", "test"):
            cand = os.path.join(ctx.workspace, candidate)
            if os.path.isdir(cand):
                argv = [python, "-m", "unittest", "discover",
                        "-s", cand, "-v"]
                break
        if argv is None:
            argv = [python, "-m", "unittest", "discover",
                    "-s", ctx.workspace, "-v"]
    result = _run(ctx, argv, timeout=timeout, code_execution=True)
    combined = (result.get("stdout") or "") + (result.get("stderr") or "")
    m = re.search(r"Ran (\d+) tests?", combined)
    result["tests_run"] = int(m.group(1)) if m else None
    result["tests_ok"] = result.get("exit_code") == 0
    return result


def run_build(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 600), 3600))
    argv = args.get("argv")
    if isinstance(argv, list) and argv:
        return _run(ctx, [str(a) for a in argv], timeout=timeout,
                    code_execution=True)
    # Deterministic default: byte-compile the workspace Python.
    return _run(ctx, [_python(ctx), "-m", "compileall", "-q",
                      ctx.workspace], timeout=timeout,
                code_execution=True)


def run_command(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 120), 1800))
    argv = args.get("argv")
    if isinstance(argv, list) and argv:
        return _run(ctx, [str(a) for a in argv], timeout=timeout,
                    code_execution=True)
    command = args.get("command")
    shell_kind = args.get("shell_kind") or "bash"
    if not isinstance(command, str) or not command.strip():
        raise ValueError("run_command needs argv or command+shell_kind")
    built = _executor.shell_argv(command, shell_kind,
                                 path_dirs=getattr(ctx, "path_dirs", None))
    if built is None:
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "shell %s is not available on this host" % shell_kind,
                "unavailable": True}
    return _run(ctx, built, timeout=timeout, code_execution=True)


def run_console(ctx, args):
    """Workspace shell console: one shell line, workspace cwd.

    Pipes, redirects, and globs work inside the workspace. The
    executor confines cwd, scrubs the environment, puts the job's
    tool directories first on PATH, caps output, and kills the
    process group on timeout/cancel. Output streams to the
    console TERMINAL tab via tool_output events.
    """
    timeout = max(1, min(int(args.get("timeout") or 120), 1800))
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("run_console needs a command")
    shell_kind = args.get("shell_kind") or (
        "powershell" if os.name == "nt" else "bash")
    built = _executor.shell_argv(command, shell_kind,
                                 path_dirs=getattr(ctx, "path_dirs", None))
    if built is None:
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "shell %s is not available on this host" % shell_kind,
                "unavailable": True}
    result = _run(ctx, built, timeout=timeout, code_execution=True)
    result["console"] = True
    result["cwd"] = ctx.workspace
    return result


def install_dependencies(ctx, args):
    """Install Python packages.

    scope=workspace (default): into the job venv — autonomous,
    job directory only, and run_python/run_tests pick the venv up
    automatically. scope=host: into the host interpreter —
    requires a consumed approval (enforced in policy + re-checked
    here).
    """
    packages = args.get("packages") or []
    if not isinstance(packages, list) or not packages:
        raise ValueError("packages must be a non-empty list")
    for pkg in packages:
        if not isinstance(pkg, str) or pkg.startswith("-") or " " in pkg:
            raise ValueError("invalid package spec: %r" % pkg)
    timeout = max(1, min(int(args.get("timeout") or 600), 1800))
    scope = str(args.get("scope") or "workspace").lower()
    if scope == "host":
        if not getattr(ctx, "approval_consumed", False):
            raise PermissionError(
                "host dependency installation requires a consumed approval")
        argv = [_executor.python_exe(), "-m", "pip", "install",
                "--no-input"] + list(packages)
        # Host scope installs into the host interpreter: host
        # backend by definition, never the QEMU guest.
        result = _run(ctx, argv, timeout=timeout, allow_network=True,
                      backend="host")
        result["scope"] = "host"
        return result
    if scope != "workspace":
        raise ValueError("scope must be workspace or host")
    from .. import capabilities as _capabilities
    # The job venv lives in the host tools directory, outside
    # the guest share: venv creation and pip installs are host
    # operations (capabilities._host_run), like every other
    # capability install.
    ok, python, detail = _capabilities.ensure_venv(
        ctx.store, ctx.job_id, ctx.workspace,
        run=lambda argv, cwd, **kw: _executor.run_argv(
            argv, cwd, path_dirs=getattr(ctx, "path_dirs", None),
            backend="host", **kw),
        cancel_check=ctx.cancel_check)
    if not ok:
        return {"ok": False, "error": detail, "scope": "workspace"}
    argv = [python, "-m", "pip", "install", "--no-input"] + list(packages)
    result = _run(ctx, argv, timeout=timeout, allow_network=True,
                  backend="host")
    result["scope"] = "workspace"
    result["venv_python"] = python
    return result


def diagnose(ctx, args):
    check = args.get("check") or ""
    serial = args.get("serial") or ""
    if check == "gpu":
        argv = ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,driver_version",
                "--format=csv,noheader"]
    elif check == "adb_devices":
        argv = ["adb", "devices", "-l"]
    elif check in DEVICE_CHECKS:
        if not SERIAL_RE.fullmatch(serial) or serial.startswith("-"):
            raise ValueError("An explicit valid ADB serial is required")
        argv = ["adb", "-s", serial, "shell"] + DEVICE_CHECKS[check]
    elif check == "host_cpu":
        argv = ["cat", "/proc/cpuinfo"] if os.name != "nt" else ["systeminfo"]
    elif check == "host_memory":
        argv = ["cat", "/proc/meminfo"] if os.name != "nt" else ["systeminfo"]
    else:
        raise ValueError("Diagnostic not allowlisted")
    # Fixed-argv host diagnostics (adb devices, nvidia-smi, host
    # /proc): host backend, policy-gated upstream. Inside the
    # QEMU guest these would report the guest, not the host.
    result = _executor.run_argv(argv, ctx.workspace, timeout=30,
                                max_output=12000,
                                path_dirs=getattr(ctx, "path_dirs", None),
                                backend="host")
    out = {"ok": result["ok"], "exit_code": result["exit_code"],
           "stdout": _policy.redact_text(result["stdout"]),
           "stderr": _policy.redact_text(result["stderr"][:2000]),
           "check": check}
    if result.get("missing_binary"):
        out["missing_binary"] = result["missing_binary"]
    return out
