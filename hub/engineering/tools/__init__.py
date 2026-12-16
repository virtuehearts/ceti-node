"""Typed tool registry for the CETI code console.

Every tool carries a JSON schema, a policy category, and an
idempotency flag. The registry validates arguments against the
schema before dispatch; authorization itself lives in
``hub.engineering.policy`` and runs in the runtime before any
handler here is invoked.
"""
import json

from . import filesystem, shell, git, adb, ssh, browser, build, memory


class ToolContext:
    def __init__(self, workspace, store=None, job_id="", task_id="",
                 step=0, data_dir="", profile=None, cancel_check=None,
                 approval_consumed=False, delegate=None, verify=None,
                 path_dirs=None, tools_dir="", capability_fetcher=None):
        self.workspace = str(workspace)
        self.store = store
        self.job_id = job_id
        self.task_id = task_id
        self.step = step
        self.data_dir = data_dir
        self.profile = profile
        self.cancel_check = cancel_check
        self.approval_consumed = approval_consumed
        self.delegate = delegate
        self.verify = verify
        # Job tool directories (capability installs + venv) that
        # take precedence over the host PATH for this job. When a
        # store+job are bound, the property recomputes them live
        # so a capability installed mid-task is immediately
        # visible to detection and execution.
        self._path_dirs = list(path_dirs or [])
        self.tools_dir = tools_dir or ""
        self.capability_fetcher = capability_fetcher

    @property
    def path_dirs(self):
        if self.store is not None and self.job_id:
            from .. import capabilities as _capabilities
            return _capabilities.job_path_dirs(self.store, self.job_id)
        return list(self._path_dirs)

    @path_dirs.setter
    def path_dirs(self, value):
        self._path_dirs = list(value or [])


class ToolSpec:
    def __init__(self, name, description, properties, required, handler,
                 category="read", idempotent=True):
        self.name = name
        self.description = description
        self.properties = properties
        self.required = list(required)
        self.handler = handler
        self.category = category
        self.idempotent = idempotent

    def schema(self):
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": {"type": "object",
                           "properties": self.properties,
                           "required": self.required,
                           "additionalProperties": False}}}


def _s(**kw):
    return kw


def _delegate_task(ctx, args):
    if ctx.delegate is None:
        return {"ok": False, "unavailable": True,
                "error": "sub-agent delegation is not wired in this context"}
    return ctx.delegate(args)


def _verify_task(ctx, args):
    if ctx.verify is None:
        return {"ok": False, "unavailable": True,
                "error": "verification is not wired in this context"}
    return ctx.verify(args)


def _tool_discovery(ctx, args):
    return {"ok": True, "tools": [
        {"name": spec.name, "description": spec.description,
         "category": spec.category, "idempotent": spec.idempotent}
        for spec in REGISTRY.values()]}


def _detect_capabilities(ctx, args):
    from .. import capabilities as _capabilities
    names = args.get("names")
    if names is not None and not isinstance(names, list):
        raise ValueError("names must be a list")
    report = _capabilities.detect_all(
        workspace=ctx.workspace, path_dirs=ctx.path_dirs,
        names=[str(n) for n in names] if names else None)
    return {"ok": True, "capabilities": report,
            "missing": [r["name"] for r in report if not r["present"]]}


def _install_capability(ctx, args):
    from .. import capabilities as _capabilities
    name = str(args.get("capability") or "")
    scope = str(args.get("scope") or "workspace").lower()
    if scope == "host" and not getattr(ctx, "approval_consumed", False):
        raise PermissionError(
            "host capability installation requires a consumed approval")
    result = _capabilities.install_capability(
        ctx.store, ctx.job_id, ctx.workspace, name, scope=scope,
        fetcher=ctx.capability_fetcher, data_dir=ctx.data_dir,
        task_id=ctx.task_id, step=ctx.step,
        cancel_check=ctx.cancel_check)
    return result


REGISTRY = {}


def _register(spec):
    REGISTRY[spec.name] = spec


_STR = {"type": "string"}
_INT = {"type": "integer"}
_ARR_STR = {"type": "array", "items": {"type": "string"}}

_register(ToolSpec("list_files", "List files in the job workspace.",
                   {"path": _STR}, [], filesystem.list_files, "read", True))
_register(ToolSpec("search_code", "Search workspace text files for a regex.",
                   {"pattern": _STR, "path": _STR}, ["pattern"],
                   filesystem.search_code, "read", True))
_register(ToolSpec("read_file", "Read a line window of a workspace file.",
                   {"path": _STR, "offset": _INT, "lines": _INT}, ["path"],
                   filesystem.read_file, "read", True))
_register(ToolSpec("read_document",
                   "Read a document (txt/md/json/csv/log, or PDF text).",
                   {"path": _STR}, ["path"], filesystem.read_document,
                   "read", True))
_register(ToolSpec("write_file", "Write a whole file in the workspace.",
                   {"path": _STR, "content": _STR}, ["path", "content"],
                   filesystem.write_file, "workspace_write", True))
_register(ToolSpec("edit_file", "Replace one exact text block in a file.",
                   {"path": _STR, "old_text": _STR, "new_text": _STR},
                   ["path", "old_text", "new_text"], filesystem.edit_file,
                   "workspace_write", False))
_register(ToolSpec("patch_file", "Apply a unified diff to one file.",
                   {"path": _STR, "diff": _STR, "old_text": _STR,
                    "new_text": _STR}, ["path"], filesystem.patch_file,
                   "workspace_write", False))
_register(ToolSpec("create_artifact", "Create a named artifact/report file.",
                   {"name": _STR, "content": _STR, "kind": _STR},
                   ["name", "content"], filesystem.create_artifact,
                   "workspace_write", True))
_register(ToolSpec("git_status", "Git status of the workspace repo.",
                   {}, [], git.git_status, "read", True))
_register(ToolSpec("git_diff", "Git diff summary (stat, optional full diff).",
                   {"path": _STR, "full": {"type": "boolean"}}, [],
                   git.git_diff, "read", True))
_register(ToolSpec("git_log", "Recent git history (oneline).",
                   {"limit": _INT}, [], git.git_log, "read", True))
_register(ToolSpec("git_commit",
                   "Stage confined paths (or all changes) and commit locally. Never pushes.",
                   {"message": _STR, "paths": _ARR_STR}, ["message"],
                   git.git_commit, "workspace_write", False))
_register(ToolSpec("run_python", "Run a workspace Python file or snippet.",
                   {"path": _STR, "code": _STR, "argv": _ARR_STR,
                    "timeout": _INT}, [], shell.run_python,
                   "execute_workspace", False))
_register(ToolSpec("run_tests", "Run the workspace test suite (unittest).",
                   {"path": _STR, "timeout": _INT}, [], shell.run_tests,
                   "execute_workspace", True))
_register(ToolSpec("run_build", "Build the workspace (argv or byte-compile).",
                   {"argv": _ARR_STR, "timeout": _INT}, [], shell.run_build,
                   "execute_workspace", False))
_register(ToolSpec("run_command",
                   "Run a command: argv list, or command with shell_kind bash/powershell/cmd.",
                   {"argv": _ARR_STR, "command": _STR,
                    "shell_kind": _STR, "timeout": _INT}, [],
                   shell.run_command, "execute_workspace", False))
_register(ToolSpec("run_console",
                   "Workspace shell console: one shell line (pipes/redirects/globs) with the workspace as cwd and job tools on PATH.",
                   {"command": _STR, "shell_kind": _STR,
                    "timeout": _INT}, ["command"],
                   shell.run_console, "execute_workspace", False))
_register(ToolSpec("install_dependencies",
                   "Install Python packages: scope workspace (job venv, autonomous) or host (approval required).",
                   {"packages": _ARR_STR, "scope": _STR,
                    "timeout": _INT}, ["packages"],
                   shell.install_dependencies, "workspace_install", False))
_register(ToolSpec("detect_capabilities",
                   "Deterministically probe which external tools (adb, git, node, compilers, browser...) are present, with versions.",
                   {"names": _ARR_STR}, [],
                   _detect_capabilities, "read", True))
_register(ToolSpec("install_capability",
                   "Install a missing capability: scope workspace downloads a pinned, checksum-verified build into the job tool dir; scope host uses the system package manager (approval required).",
                   {"capability": _STR, "scope": _STR}, ["capability"],
                   _install_capability, "workspace_install", False))
_register(ToolSpec("diagnose",
                   "Read-only diagnostic: gpu, adb_devices, cpu, memory, build, partitions, kernel, mounts, host_cpu, host_memory.",
                   {"check": _STR, "serial": _STR}, ["check"],
                   shell.diagnose, "read", True))
_register(ToolSpec("adb_audit", "Read-only ADB audit for an explicit serial.",
                   {"serial": _STR, "checks": _ARR_STR}, ["serial"],
                   adb.adb_audit, "read", True))
_register(ToolSpec("ssh_run",
                   "Run one argv command on an operator-stored SSH host (approval required).",
                   {"host_id": _STR, "argv": _ARR_STR, "timeout": _INT},
                   ["host_id", "argv"], ssh.ssh_run, "host_privileged", False))
_register(ToolSpec("web_research",
                   "Web research: fetch a URL, or search the web by query (untrusted output).",
                   {"url": _STR, "query": _STR, "timeout": _INT}, [],
                   browser.web_research, "network", True))
_register(ToolSpec("fetch_url", "Fetch one URL (untrusted output, bounded).",
                   {"url": _STR, "timeout": _INT}, ["url"],
                   browser.fetch_url, "network", True))
_register(ToolSpec("browser_automation",
                   "Open a URL in a headless browser when Playwright is available.",
                   {"url": _STR, "timeout": _INT}, ["url"],
                   browser.browser_automation, "network", False))
_register(ToolSpec("verify_task", "Run independent acceptance verification.",
                   {"criteria": {"type": "array"}}, [], _verify_task,
                   "read", True))
_register(ToolSpec("delegate_task",
                   "Delegate a bounded sub-task to a child job (depth/budget/capability capped), or to a worker backend such as the hosted Mya agent (backend='mya-agent'; runs under console policy/budgets/receipts; output is a claim until verified).",
                   {"goal": _STR, "max_calls": _INT,
                    "backend": _STR,
                    "criteria": {"type": "array"}}, ["goal"],
                   _delegate_task, "execute_workspace", False))
_register(ToolSpec("tool_discovery", "List the available tools.",
                   {}, [], _tool_discovery, "read", True))
_register(ToolSpec("memory_search",
                   "Search task memory, verified procedures, and (when reachable) long-term vector memory.",
                   {"query": _STR, "limit": _INT}, ["query"],
                   memory.memory_search, "read", True))
_register(ToolSpec("list_skills",
                   "List operator-managed workspace skills (skills/<name>/SKILL.md).",
                   {}, [], memory.list_skills, "read", True))


def tool_schemas():
    return [spec.schema() for spec in REGISTRY.values()]


def get_spec(name):
    return REGISTRY.get(name)


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def validate_args(spec, args):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for key in spec.required:
        if key not in args or args[key] is None:
            raise ValueError("missing required argument: %s" % key)
    for key, value in args.items():
        prop = spec.properties.get(key)
        if prop is None:
            raise ValueError("unknown argument for %s: %s" % (spec.name, key))
        check = _TYPE_CHECKS.get(prop.get("type"))
        if check is not None and not check(value):
            raise ValueError("argument %s must be %s" % (key, prop.get("type")))
    return args


def execute_tool(ctx, name, args):
    """Validate + dispatch one tool call. Returns a dict result."""
    spec = REGISTRY.get(name)
    if spec is None:
        return {"ok": False, "error": "unknown tool: %s" % name}
    try:
        validate_args(spec, args or {})
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    try:
        result = spec.handler(ctx, args or {})
    except PermissionError as e:
        return {"ok": False, "error": str(e), "denied": True}
    except (ValueError, FileNotFoundError) as e:
        return {"ok": False, "error": str(e)}
    if isinstance(result, str):
        return {"ok": True, "content": result}
    if not isinstance(result, dict):
        return {"ok": True, "content": json.dumps(result, default=str)}
    return result
