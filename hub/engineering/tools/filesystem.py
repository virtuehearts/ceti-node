"""Filesystem tools: scoped reads/writes inside the job workspace."""
import difflib
import hashlib
import json
import os
import re

from .. import policy as _policy
from .. import executor as _executor

MAX_READ_BYTES = 500_000
MAX_WRITE_BYTES = 1_000_000
DOC_SUFFIXES = {".txt", ".md", ".json", ".csv", ".log"}
# The console's File diffs pane renders `diff` job events; the
# event detail column caps at 4000 chars, so stay under it.
_DIFF_EVENT_CAP = 3500
_DIFF_RESULT_CAP = 2000


def _unified_diff(path, before, after):
    diff = "\n".join(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile="a/" + path, tofile="b/" + path, lineterm=""))
    return _policy.redact_text(diff)


def _emit_diff(ctx, tool, path, before, after):
    """Record a file change as a `diff` job event (the console
    renders these in its File diffs pane) and return the diff
    for the tool result, capped. No-op when nothing changed."""
    if before == after:
        return ""
    diff = _unified_diff(path, before, after)
    if ctx.store is not None:
        try:
            ctx.store.add_event(ctx.job_id, "diff",
                                diff[:_DIFF_EVENT_CAP],
                                task_id=ctx.task_id,
                                data={"tool": tool, "path": path})
        except Exception:
            pass
    return diff[:_DIFF_RESULT_CAP]


def _rel(ctx, path):
    return _policy.confined_path(ctx.workspace, path)


def list_files(ctx, args):
    path = args.get("path") or "."
    full = _policy.confined_path(ctx.workspace, path)
    if not os.path.isdir(full):
        raise ValueError("not a folder: %r" % path)
    out = []
    for base, dirs, files in os.walk(full):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in sorted(files):
            p = os.path.join(base, name)
            if os.path.islink(p):
                continue
            out.append(os.path.relpath(p, ctx.workspace).replace(os.sep, "/"))
            if len(out) >= 500:
                break
    return {"ok": True, "files": out}


def search_code(ctx, args):
    pattern = args.get("pattern") or ""
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ValueError("bad pattern: %s" % e)
    path = args.get("path") or "."
    full = _policy.confined_path(ctx.workspace, path)
    hits = []
    targets = [full] if os.path.isfile(full) else None
    if targets is None:
        targets = []
        for base, dirs, files in os.walk(full):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for name in sorted(files):
                targets.append(os.path.join(base, name))
    for p in targets:
        if os.path.islink(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                for n, line in enumerate(f, start=1):
                    if rx.search(line):
                        hits.append({"path": os.path.relpath(p, ctx.workspace).replace(os.sep, "/"),
                                     "line": n,
                                     "text": _policy.redact_text(line.rstrip()[:240])})
                        if len(hits) >= 100:
                            return {"ok": True, "hits": hits}
        except OSError:
            continue
    return {"ok": True, "hits": hits}


def read_file(ctx, args):
    path = args.get("path") or ""
    full = _policy.confined_path(ctx.workspace, path, must_exist=True)
    if not os.path.isfile(full):
        raise ValueError("no such file: %r" % path)
    offset = max(0, int(args.get("offset") or 0))
    lines = max(1, min(int(args.get("lines") or 120), 400))
    with open(full, encoding="utf-8", errors="replace") as f:
        rows = f.readlines()
    chunk = "".join(rows[offset:offset + lines])
    with open(full, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    return {"ok": True, "path": path, "content": _policy.redact_text(chunk),
            "total_lines": len(rows), "offset": offset,
            "sha256": digest, "private": True}


def read_document(ctx, args):
    path = args.get("path") or ""
    full = _policy.confined_path(ctx.workspace, path, must_exist=True)
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".pdf":
        from ...pdftext import extract_pdf_text
        text = extract_pdf_text(full)
    elif suffix in DOC_SUFFIXES:
        if os.path.getsize(full) > MAX_READ_BYTES:
            raise ValueError("document too large")
        with open(full, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if suffix == ".json":
            try:
                text = json.dumps(json.loads(text), indent=2)[:MAX_READ_BYTES]
            except Exception:
                pass
    else:
        raise ValueError("unsupported document type: %s" % suffix)
    return {"ok": True, "path": path,
            "content": _policy.redact_text(text[:60000]), "private": True}


def _snapshot(ctx, paths):
    if ctx.store is not None:
        _executor.snapshot_files(ctx.store, ctx.job_id, ctx.workspace,
                                 paths, step=ctx.step, task_id=ctx.task_id)


def _syntax_check(path, content):
    """Deterministic syntax validation for Python writes.

    Returns an error string when the written content is not
    valid Python, else None. The file stays written (the
    snapshot supports rollback); the caller reports the
    error so the model fixes syntax immediately instead of
    discovering it through a failing test run.
    """
    if not path.endswith(".py"):
        return None
    try:
        compile(content, path, "exec")
    except SyntaxError as exc:
        return ("syntax error in %s at line %s: %s — the file "
                "was written; fix the syntax"
                % (path, exc.lineno, exc.msg))
    return None


def write_file(ctx, args):
    path = args.get("path") or ""
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError("file too large")
    full = _rel(ctx, path)
    before = ""
    if os.path.isfile(full):
        with open(full, encoding="utf-8", errors="replace") as f:
            before = f.read()
    _snapshot(ctx, [path])
    os.makedirs(os.path.dirname(full) or ctx.workspace, exist_ok=True)
    tmp = full + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, full)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    out = {"ok": True, "path": path, "bytes": len(content.encode("utf-8")),
           "sha256": digest}
    diff = _emit_diff(ctx, "write_file", path, before, content)
    if diff:
        out["diff"] = diff
    syntax_error = _syntax_check(path, content)
    if syntax_error:
        out["ok"] = False
        out["syntax_error"] = syntax_error
    return out


def edit_file(ctx, args):
    path = args.get("path") or ""
    old = args.get("old_text") or ""
    new = args.get("new_text")
    if not isinstance(new, str) or not old:
        raise ValueError("old_text and new_text are required")
    full = _policy.confined_path(ctx.workspace, path, must_exist=True)
    with open(full, encoding="utf-8") as f:
        text = f.read()
    count = text.count(old)
    if count == 0:
        raise ValueError("old_text not found in %s" % path)
    if count > 1:
        # Deterministic disambiguation: name each occurrence's
        # line and suggest a uniquely-matching old_text built
        # by extending the first occurrence upward until it is
        # unique. Models otherwise repeat the ambiguous edit.
        lines = text.splitlines()
        starts = []
        pos = 0
        while True:
            idx = text.find(old, pos)
            if idx < 0:
                break
            starts.append(text.count("\n", 0, idx) + 1)
            pos = idx + 1
        span = old.count("\n") + 1
        candidates = []
        for start_line in starts:
            first = start_line - 1
            for extra in range(1, 4):
                lo = max(0, first - extra)
                candidate = "\n".join(lines[lo:first + span])
                if text.count(candidate) == 1:
                    candidates.append(candidate)
                    break
        suggestion = ("; unique old_text options: %s"
                      % "; ".join(repr(c) for c in candidates)
                      if candidates else "")
        raise ValueError(
            "old_text occurs %d times in %s (lines %s); "
            "include surrounding context to make it unique%s"
            % (count, path, ", ".join(str(s) for s in starts),
               suggestion))
    _snapshot(ctx, [path])
    updated = text.replace(old, new)
    tmp = full + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(updated)
    os.replace(tmp, full)
    out = {"ok": True, "path": path,
           "sha256": hashlib.sha256(updated.encode("utf-8")).hexdigest()}
    diff = _emit_diff(ctx, "edit_file", path, text, updated)
    if diff:
        out["diff"] = diff
    syntax_error = _syntax_check(path, updated)
    if syntax_error:
        out["ok"] = False
        out["syntax_error"] = syntax_error
    return out


def patch_file(ctx, args):
    """Apply a unified diff (single file) or an exact replacement."""
    if args.get("old_text") is not None:
        return edit_file(ctx, args)
    path = args.get("path") or ""
    diff = args.get("diff") or ""
    full = _policy.confined_path(ctx.workspace, path, must_exist=True)
    with open(full, encoding="utf-8") as f:
        raw_before = f.read()
    lines = raw_before.splitlines()
    # Minimal unified-diff applier: hunks with @@ -a,b +c,d @@ and
    # context/removal/addition lines. Context must match exactly.
    result = []
    src_idx = 0
    diff_lines = diff.splitlines()
    i = 0
    applied = 0
    while i < len(diff_lines):
        line = diff_lines[i]
        m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if not m:
            i += 1
            continue
        start = int(m.group(1)) - 1
        if start < src_idx:
            raise ValueError("overlapping patch hunks")
        result.extend(lines[src_idx:start])
        src_idx = start
        i += 1
        while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
            dline = diff_lines[i]
            if dline.startswith(" "):
                if src_idx >= len(lines) or lines[src_idx] != dline[1:]:
                    raise ValueError("patch context mismatch at line %d" % (src_idx + 1))
                result.append(lines[src_idx]); src_idx += 1
            elif dline.startswith("-"):
                if src_idx >= len(lines) or lines[src_idx] != dline[1:]:
                    raise ValueError("patch removal mismatch at line %d" % (src_idx + 1))
                src_idx += 1
            elif dline.startswith("+"):
                result.append(dline[1:])
            elif dline.startswith("\\"):
                pass
            else:
                raise ValueError("unsupported patch line: %r" % dline[:40])
            i += 1
        applied += 1
    if applied == 0:
        raise ValueError("no patch hunks found")
    result.extend(lines[src_idx:])
    updated = "\n".join(result) + "\n"
    _snapshot(ctx, [path])
    tmp = full + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(updated)
    os.replace(tmp, full)
    out = {"ok": True, "path": path, "hunks": applied,
           "sha256": hashlib.sha256(updated.encode("utf-8")).hexdigest()}
    diff = _emit_diff(ctx, "patch_file", path, raw_before, updated)
    if diff:
        out["diff"] = diff
    syntax_error = _syntax_check(path, updated)
    if syntax_error:
        out["ok"] = False
        out["syntax_error"] = syntax_error
    return out


def create_artifact(ctx, args):
    name = args.get("name") or ""
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    rel = "artifacts/" + os.path.basename(name)
    if not os.path.basename(name):
        raise ValueError("artifact name required")
    result = write_file(ctx, {"path": rel, "content": content})
    artifact_id = None
    if ctx.store is not None:
        artifact_id = ctx.store.add_artifact(
            ctx.job_id, rel, sha256=result["sha256"],
            size=result["bytes"], kind=args.get("kind") or "report",
            task_id=ctx.task_id)
    return {"ok": True, "artifact_id": artifact_id, "path": rel,
            "sha256": result["sha256"], "bytes": result["bytes"]}
