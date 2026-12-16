"""SSH execution to operator-stored hosts only.

Separate from the manual sshterm terminal: this tool runs one
argv command on a host the operator already stored via
``hub.sshterm.SshStore``, with strict host-key checking. The
model supplies a stored ``host_id`` and a remote argv — never a
hostname, username, or key. Authorization (allow_ssh + approval)
happens in policy before this handler runs.
"""
import os
import shlex
import subprocess

from .. import policy as _policy


def ssh_run(ctx, args):
    if not getattr(ctx, "approval_consumed", False):
        raise PermissionError("SSH execution requires a consumed approval")
    host_id = args.get("host_id") or ""
    remote_argv = args.get("argv")
    if not isinstance(remote_argv, list) or not remote_argv:
        raise ValueError("argv must be a non-empty list")
    remote_argv = [str(a) for a in remote_argv]
    from ...sshterm import SshStore, validate_id
    validate_id(host_id)
    store = SshStore(ctx.data_dir)
    host = store.get_host(host_id)
    if host is None:
        raise ValueError("unknown stored host: %r" % host_id)
    key_path = ""
    if host.get("key_id"):
        key_path = store.key_path(host["key_id"])
        if not os.path.exists(key_path):
            raise ValueError("stored host key is missing")
    argv = ["ssh", "-p", str(host.get("port") or 22),
            "-o", "StrictHostKeyChecking=yes",
            "-o", "IdentitiesOnly=yes",
            "-o", "UserKnownHostsFile=" + store.known_hosts_path,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15"]
    if host.get("username"):
        argv += ["-l", host["username"]]
    if key_path:
        argv += ["-i", key_path]
    argv.append(host["host"])
    argv.append(shlex.join(remote_argv))
    timeout = max(1, min(int(args.get("timeout") or 120), 1800))
    r = subprocess.run(argv, shell=False, capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    return {"ok": r.returncode == 0, "exit_code": r.returncode,
            "stdout": _policy.redact_text((r.stdout or "")[:20000]),
            "stderr": _policy.redact_text((r.stderr or "")[:4000]),
            "host_id": host_id}
