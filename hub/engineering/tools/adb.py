"""Read-only ADB audit with an explicit serial and fixed argv."""
import re

from .. import executor as _executor
from .. import policy as _policy

SERIAL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

AUDIT_CHECKS = {
    "build": ["getprop", "ro.build.display.id"],
    "model": ["getprop", "ro.product.model"],
    "device": ["getprop", "ro.product.device"],
    "cpu": ["cat", "/proc/cpuinfo"],
    "memory": ["cat", "/proc/meminfo"],
    "partitions": ["cat", "/proc/partitions"],
    "kernel": ["uname", "-a"],
    "mounts": ["cat", "/proc/mounts"],
    "cmdline": ["cat", "/proc/cmdline"],
    "properties": ["getprop"],
}


def adb_audit(ctx, args):
    serial = args.get("serial") or ""
    if not SERIAL_RE.fullmatch(serial) or serial.startswith("-"):
        raise ValueError("An explicit valid ADB serial is required")
    checks = args.get("checks") or ["build", "model", "kernel"]
    if not isinstance(checks, list):
        raise ValueError("checks must be a list")
    results = {}
    missing = ""
    for check in checks:
        if check not in AUDIT_CHECKS:
            raise ValueError("ADB check not allowlisted: %r" % check)
        argv = ["adb", "-s", serial, "shell"] + AUDIT_CHECKS[check]
        # adb talks to host-attached devices: host backend,
        # fixed argv, policy-gated upstream.
        result = _executor.run_argv(argv, ctx.workspace, timeout=30,
                                    max_output=12000,
                                    path_dirs=getattr(ctx, "path_dirs", None),
                                    backend="host")
        if result.get("missing_binary"):
            missing = result["missing_binary"]
        results[check] = {
            "ok": result["ok"], "exit_code": result["exit_code"],
            "stdout": _policy.redact_text(result["stdout"]),
            "stderr": _policy.redact_text(result["stderr"][:1000])}
    out = {"ok": all(r["ok"] for r in results.values()),
           "serial": serial, "results": results, "read_only": True}
    if missing:
        out["missing_binary"] = missing
    return out
