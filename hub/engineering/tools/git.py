"""Git tools (read-only status/diff via fixed argv)."""
import os

from .. import executor as _executor
from .. import policy as _policy


def _git(ctx, argv):
    if not os.path.isdir(os.path.join(ctx.workspace, ".git")):
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "workspace is not a git repository",
                "not_a_repo": True}
    result = _executor.run_argv(["git", "-C", ctx.workspace] + argv,
                                ctx.workspace, timeout=60)
    result["stdout"] = _policy.redact_text(result.get("stdout", ""))
    result["stderr"] = _policy.redact_text(result.get("stderr", ""))
    return result


def git_status(ctx, args):
    return _git(ctx, ["status", "--porcelain=v1", "--branch"])


def git_diff(ctx, args):
    argv = ["diff", "--stat"]
    if args.get("path"):
        _policy.confined_path(ctx.workspace, args["path"])
        argv += ["--", args["path"]]
    stat = _git(ctx, argv)
    if args.get("full"):
        full_argv = ["diff"]
        if args.get("path"):
            full_argv += ["--", args["path"]]
        full = _git(ctx, full_argv)
        stat["diff"] = full.get("stdout", "")[:20000]
    return stat
