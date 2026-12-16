"""Worker backends: delegate a task to a loadable engine.

The console (Runtime) remains authoritative: it owns mission
state, budgets, policy, verification, and REGULA receipts. A
worker backend receives a task spec (objective + workspace +
budget slice + policy profile) and returns structured evidence.
A worker's summary is a CLAIM, never a completion — the
console's deterministic verifier decides completion.

MyaAgentBackend hosts the existing Mya agent (Jero.os.001,
~/workspace/jero-agent-v2) as a module inside the console:

- The agent's brain runs in-process with its own persona and
  context (its data dir is a per-delegation temp copy seeded
  from the agent's own data files — persona/memory stay hers).
- The agent's model calls route through the console Router
  (role=worker), so the console's privacy gate, provider
  selection, and usage accounting apply; the delegation's
  budget slice is enforced by the backend adapter.
- The agent's shell/build executions run through the console
  executor (Landlock/QEMU isolation) after console policy
  authorization, and every material action is reported to the
  console's receipt callback. The agent's own shell policy and
  grants remain as a second layer — defense in depth, never a
  substitute for console policy.
- Tool surface is restricted by the job policy: shell, files,
  calc, time by default. fetch/browse/download/node/memory/
  build stay disabled unless a future policy grant enables
  them; the worker never inherits privileges silently.

What is hosted vs driven: the agent is HOSTED (imported and
run in the console process with console-provided sandbox,
backend, and grants objects). It is not driven through its
HTTP API. Remaining: the agent's vector memory and node tools
are not wired in worker mode (memory tool disabled); its
scheduler/heartbeat stay with the standalone agent.
"""
import json
import os
import sys
import tempfile
import time

from . import executor, policy


class WorkerResult:
    def __init__(self, status, summary="", evidence=None,
                 usage=None, duration_s=0.0, backend=""):
        self.status = status  # completed_claim|failed|budget_exhausted|unavailable
        self.summary = summary
        self.evidence = evidence or []
        self.usage = usage or {"calls": 0, "input_tokens": 0,
                                "output_tokens": 0}
        self.duration_s = duration_s
        self.backend = backend

    def to_dict(self):
        return {"status": self.status, "summary": self.summary,
                "evidence": self.evidence, "usage": self.usage,
                "duration_s": self.duration_s,
                "backend": self.backend}


class WorkerBackend:
    name = "base"

    def delegate(self, spec):
        raise NotImplementedError


def agent_dir():
    env = os.environ.get("CETI_MYA_AGENT_DIR")
    if env:
        return env
    return os.path.expanduser("~/workspace/jero-agent-v2")


def _load_agent_modules():
    """Import the Mya agent modules (bare-name imports inside
    the agent require its directory on sys.path)."""
    directory = agent_dir()
    if not os.path.isdir(directory):
        raise RuntimeError(
            "Mya agent not found at %s (set CETI_MYA_AGENT_DIR)"
            % directory)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    import backends as agent_backends
    import brain as agent_brain
    import grants as agent_grants
    import sandbox as agent_sandbox
    import tools as agent_tools
    return {"backends": agent_backends, "brain": agent_brain,
            "grants": agent_grants, "sandbox": agent_sandbox,
            "tools": agent_tools}


class _ConsoleHost:
    """Console-side execution + policy + evidence for one
    delegation. Every worker tool execution passes through
    here: console policy authorizes, the console executor runs
    it sandboxed, and the receipt callback records it."""

    def __init__(self, spec):
        self.workspace = os.path.abspath(spec["workspace"])
        self.profile = spec.get("profile") or policy.CapabilityProfile()
        self.on_action = spec.get("on_action") or (lambda action: None)
        self.evidence = []

    def authorize(self, tool, args):
        decision = policy.authorize(
            tool, args, "worker-delegation", profile=self.profile,
            isolation=executor.isolation_label())
        return decision

    def execute(self, argv, tool="run_command", timeout=120):
        decision = self.authorize(tool, {"argv": list(argv)})
        if not decision.allowed:
            result = {"ok": False, "exit_code": None, "stdout": "",
                      "stderr": "console policy denied: %s"
                                % decision.reason,
                      "timed_out": False, "cancelled": False,
                      "isolation": executor.isolation_label(),
                      "duration_s": 0.0}
        else:
            result = executor.run_argv(
                argv, cwd=self.workspace, timeout=timeout,
                require_isolation=decision.requires_isolation)
        action = {"tool": tool, "argv": list(argv),
                  "ok": result.get("ok"),
                  "exit_code": result.get("exit_code"),
                  "isolation": result.get("isolation"),
                  "denied": not decision.allowed}
        self.evidence.append(action)
        try:
            self.on_action(action)
        except Exception:
            pass
        return result

    def file_op(self, tool, args):
        decision = self.authorize(tool, args)
        action = {"tool": tool, "args": {k: str(v)[:200]
                                         for k, v in args.items()},
                  "ok": decision.allowed,
                  "denied": not decision.allowed}
        self.evidence.append(action)
        try:
            self.on_action(action)
        except Exception:
            pass
        return decision


class MyaAgentBackend(WorkerBackend):
    name = "mya-agent"
    DEFAULT_TOOLS = ("shell", "files", "calc", "time")

    def delegate(self, spec):
        started = time.time()
        try:
            modules = _load_agent_modules()
        except Exception as e:
            return WorkerResult("unavailable", str(e),
                                backend=self.name,
                                duration_s=time.time() - started)
        host = _ConsoleHost(spec)
        budget = spec.get("budget_slice") or {}
        router = spec.get("router")
        if router is None:
            return WorkerResult(
                "unavailable",
                "delegation requires the console router",
                backend=self.name,
                duration_s=time.time() - started)
        usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        max_calls = int(budget.get("max_calls") or 12)
        agent_backends = modules["backends"]

        class ConsoleChatBackend(agent_backends.ChatBackend):
            name = "console-router"
            context_tokens = 8192

            def complete_messages(self, messages, max_tokens=512,
                                  temperature=0.3, thinking=True):
                if usage["calls"] >= max_calls:
                    raise agent_backends.BackendError(
                        "worker budget slice exhausted (%d calls)"
                        % max_calls)
                result = router.complete(
                    messages=messages, tools=None, kind="chat",
                    role="worker", disclosure_policy=spec.get(
                        "disclosure_policy", "local_only"),
                    allow_escalation=False)
                usage["calls"] += 1
                usage["input_tokens"] += int(
                    result.get("prompt_tokens") or 0)
                usage["output_tokens"] += int(
                    result.get("completion_tokens") or 0)
                return result.get("content") or ""

        agent_sandbox = modules["sandbox"]

        class ConsoleSandbox(agent_sandbox.Sandbox):
            def _run(self, argv):
                result = host.execute(
                    [str(a) for a in argv], tool="run_python",
                    timeout=self.timeout)
                return {"ok": bool(result.get("ok")),
                        "returncode": result.get("exit_code"),
                        "timed_out": bool(result.get("timed_out")),
                        "stdout": (result.get("stdout") or "")[
                            :self.max_output],
                        "stderr": (result.get("stderr") or "")[
                            :self.max_output]}

            def write(self, name, content):
                decision = host.file_op(
                    "write_file", {"path": name})
                if not decision.allowed:
                    raise agent_sandbox.SandboxError(
                        "console policy denied write: %s"
                        % decision.reason)
                return super().write(name, content)

            def read(self, name):
                decision = host.file_op("read_file", {"path": name})
                if not decision.allowed:
                    raise agent_sandbox.SandboxError(
                        "console policy denied read: %s"
                        % decision.reason)
                return super().read(name)

        agent_tools = modules["tools"]

        class ConsoleToolRegistry(agent_tools.ToolRegistry):
            def _shell(self, args):
                import shlex
                command = (args.get("command") or "").strip()
                if not command:
                    raise agent_tools.ToolError("shell needs a command")
                try:
                    argv = shlex.split(command)
                except ValueError as e:
                    raise agent_tools.ToolError(
                        "cannot parse command: %s" % e)
                # The agent's own shell policy + grants stay as
                # a second layer under console policy.
                agent_tools._shell_check_policy(
                    command, argv, self.workspace, self.grants)
                result = host.execute(argv, tool="run_command")
                out = (result.get("stdout") or "") + \
                    (result.get("stderr") or "")
                return "exit %s\n%s" % (result.get("exit_code"), out)

        allowed_tools = set(spec.get("tools_allow")
                            or self.DEFAULT_TOOLS)
        data_dir = tempfile.mkdtemp(prefix="ceti-mya-worker-")
        grants_path = os.path.join(data_dir, "grants.json")
        with open(grants_path, "w") as f:
            json.dump({"scopes": ["workspace"]}, f)
        grants = modules["grants"].Grants(grants_path)
        sandbox = ConsoleSandbox(host.workspace)
        enabled = {name: (name in allowed_tools)
                   for name in ("shell", "files", "fetch", "download",
                                "browse", "memory", "build", "calc",
                                "time", "node")}
        registry = ConsoleToolRegistry(
            host.workspace, sandbox, None, None,
            enabled=enabled, grants=grants)

        agent_brain = modules["brain"]

        class HostedBrain(agent_brain.JeroBrain):
            def _local_backend(self):
                return ConsoleChatBackend()

        config = {
            "local_url": "http://127.0.0.1/console-router",
            "local_model": "console-router",
            "routing": ["local"],
            "hub_data_dir": os.path.join(data_dir, "hub-data"),
        }
        brain = HostedBrain(data_dir, config=config, tools=registry,
                            vector=None, ledger=None)
        try:
            brain.set_routing(["local"])
        except Exception:
            pass
        try:
            answer = brain.ask(spec["objective"], learn=False,
                               history=False)
        except Exception as e:
            return WorkerResult(
                "failed", "%s: %s" % (type(e).__name__, e),
                evidence=host.evidence, usage=usage,
                backend=self.name,
                duration_s=time.time() - started)
        trace = answer.get("trace") or []
        evidence = list(host.evidence)
        for step in trace:
            evidence.append({
                "tool": "worker:%s" % step.get("tool"),
                "args": {k: str(v)[:200] for k, v in
                         (step.get("args") or {}).items()},
                "result": str(step.get("result") or "")[:500]})
        if usage["calls"] >= max_calls and answer.get("tier") != "agent":
            status = "budget_exhausted"
        elif answer.get("tier") == "agent":
            status = "completed_claim"
        else:
            status = "failed"
        return WorkerResult(
            status, answer.get("text") or "", evidence=evidence,
            usage=usage, backend=self.name,
            duration_s=time.time() - started)


BACKENDS = {"mya-agent": MyaAgentBackend}


def get_backend(name):
    cls = BACKENDS.get(str(name or "mya-agent"))
    return cls() if cls else None
