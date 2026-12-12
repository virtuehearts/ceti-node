"""Shell/execution tools: argv-only, confined, capped."""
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


def _run(ctx, argv, timeout=120, allow_network=False):
    result = _executor.run_argv(
        argv, ctx.workspace, timeout=timeout,
        cancel_check=ctx.cancel_check, allow_network=allow_network)
    result["stdout"] = _policy.redact_text(result.get("stdout", ""))
    result["stderr"] = _policy.redact_text(result.get("stderr", ""))
    return result


def run_python(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 60), 600))
    if args.get("path"):
        full = _policy.confined_path(ctx.workspace, args["path"],
                                     must_exist=True)
        argv = [_executor.python_exe(), "-I", full]
        argv += [str(a) for a in args.get("argv") or []]
        return _run(ctx, argv, timeout=timeout)
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("run_python needs path or code")
    tmp_dir = os.path.join(ctx.workspace, ".eng-tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    script = os.path.join(tmp_dir, "snippet.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(code)
    return _run(ctx, [_executor.python_exe(), "-I", script], timeout=timeout)


def run_tests(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 300), 1800))
    target = args.get("path") or "tests"
    full = _policy.confined_path(ctx.workspace, target)
    if os.path.isfile(full):
        argv = [_executor.python_exe(), "-m", "unittest", "-v",
                os.path.relpath(full, ctx.workspace).replace(os.sep, "/")]
        # unittest module form needs a module path; run the file form.
        argv = [_executor.python_exe(), "-m", "unittest", "-v"]
        start_dir = os.path.dirname(full)
        argv = [_executor.python_exe(), "-m", "unittest", "discover",
                "-s", start_dir, "-p", os.path.basename(full), "-v"]
    elif os.path.isdir(full):
        argv = [_executor.python_exe(), "-m", "unittest", "discover",
                "-s", full, "-v"]
    else:
        # No tests directory: discover from the workspace root.
        argv = [_executor.python_exe(), "-m", "unittest", "discover",
                "-s", ctx.workspace, "-v"]
    result = _run(ctx, argv, timeout=timeout)
    combined = (result.get("stdout") or "") + (result.get("stderr") or "")
    m = re.search(r"Ran (\d+) tests?", combined)
    result["tests_run"] = int(m.group(1)) if m else None
    result["tests_ok"] = result.get("exit_code") == 0
    return result


def run_build(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 600), 3600))
    argv = args.get("argv")
    if isinstance(argv, list) and argv:
        return _run(ctx, [str(a) for a in argv], timeout=timeout)
    # Deterministic default: byte-compile the workspace Python.
    return _run(ctx, [_executor.python_exe(), "-m", "compileall", "-q",
                      ctx.workspace], timeout=timeout)


def run_command(ctx, args):
    timeout = max(1, min(int(args.get("timeout") or 120), 1800))
    argv = args.get("argv")
    if isinstance(argv, list) and argv:
        return _run(ctx, [str(a) for a in argv], timeout=timeout)
    command = args.get("command")
    shell_kind = args.get("shell_kind") or "bash"
    if not isinstance(command, str) or not command.strip():
        raise ValueError("run_command needs argv or command+shell_kind")
    built = _executor.shell_argv(command, shell_kind)
    if built is None:
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "shell %s is not available on this host" % shell_kind,
                "unavailable": True}
    return _run(ctx, built, timeout=timeout)


def install_dependencies(ctx, args):
    # Authorization (network + approval + allow_install) happens in
    # policy.authorize before this handler runs; re-check the
    # approval consumption marker the runtime sets on the context.
    if not getattr(ctx, "approval_consumed", False):
        raise PermissionError("dependency installation requires a consumed approval")
    packages = args.get("packages") or []
    if not isinstance(packages, list) or not packages:
        raise ValueError("packages must be a non-empty list")
    for pkg in packages:
        if not isinstance(pkg, str) or pkg.startswith("-") or " " in pkg:
            raise ValueError("invalid package spec: %r" % pkg)
    timeout = max(1, min(int(args.get("timeout") or 600), 1800))
    argv = [_executor.python_exe(), "-m", "pip", "install",
            "--no-input"] + list(packages)
    return _run(ctx, argv, timeout=timeout, allow_network=True)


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
    result = _executor.run_argv(argv, ctx.workspace, timeout=30,
                                max_output=12000)
    return {"ok": result["ok"], "exit_code": result["exit_code"],
            "stdout": _policy.redact_text(result["stdout"]),
            "stderr": _policy.redact_text(result["stderr"][:2000]),
            "check": check}
