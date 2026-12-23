"""Git tools (status/diff/log reads + confined commits).

Commits stay inside the workspace repository. There is no push
tool: publication is an external_publish action and goes through
the approval-gated command path, never a silent side effect.
"""
import os

from .. import executor as _executor
from .. import policy as _policy


def _git(ctx, argv, timeout=60):
    # .git is a directory in a normal clone and a file in a
    # linked worktree; both are valid repositories.
    if not os.path.exists(os.path.join(ctx.workspace, ".git")):
        return {"ok": False, "exit_code": None, "stdout": "",
                "stderr": "workspace is not a git repository",
                "not_a_repo": True}
    # Fixed-argv git on the workspace repository: host backend.
    # A linked worktree's gitdir lives outside the workspace
    # share, so guest git cannot resolve it; host execution
    # keeps Landlock confinement (gitdir granted) where present.
    result = _executor.run_argv(["git", "-C", ctx.workspace] + argv,
                                ctx.workspace, timeout=timeout,
                                path_dirs=getattr(ctx, "path_dirs", None),
                                backend="host")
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


def git_log(ctx, args):
    limit = max(1, min(int(args.get("limit") or 10), 100))
    return _git(ctx, ["log", "--oneline", "-n", str(limit)])


def git_commit(ctx, args):
    """Stage confined paths (or all changes) and commit locally.

    Never pushes. Paths are workspace-confined; credential-shaped
    paths are refused by policy classification upstream and again
    here as a belt.
    """
    message = str(args.get("message") or "").strip()
    if not message or len(message) > 500:
        raise ValueError("git_commit needs a 1-500 char message")
    paths = args.get("paths")
    if paths:
        if not isinstance(paths, list):
            raise ValueError("paths must be a list")
        confined = []
        for rel in paths:
            _policy.confined_path(ctx.workspace, str(rel))
            confined.append(str(rel))
        add = _git(ctx, ["add", "--"] + confined)
    else:
        add = _git(ctx, ["add", "-A"])
    if not add.get("ok"):
        return add
    staged = _git(ctx, ["diff", "--cached", "--stat"])
    if not (staged.get("stdout") or "").strip():
        return {"ok": False, "error": "nothing staged to commit",
                "stdout": "", "stderr": ""}
    commit = _git(ctx, ["-c", "user.name=CETI Mya-04",
                        "-c", "user.email=mya04@ceti.local",
                        "commit", "-m", message], timeout=120)
    if commit.get("ok"):
        head = _git(ctx, ["rev-parse", "HEAD"])
        commit["commit"] = (head.get("stdout") or "").strip()
        commit["staged_stat"] = (staged.get("stdout") or "")[:4000]
    return commit
