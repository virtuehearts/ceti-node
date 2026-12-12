"""Permission enforcement outside the LLM.

The model proposes tool calls; this module decides. Project files
(AGENTS.md, SECURITY.md, ...) are guidance for the model and can
never widen these decisions — authorization reads only the
operator-supplied capability profile and stored approvals.

Categories: read, workspace_write, execute_workspace, network,
host_privileged, destructive, disk, firmware, credential,
external_publish.

Auto-allowed: scoped reads and reversible workspace writes/checks.
Everything else needs a stored, one-use approval bound to the
canonical action digest, job, target, and an expiry. Disk and
firmware actions are disabled outright unless the profile
explicitly enables them *and* an approval is consumed.
"""
import hashlib
import json
import os
import re

CATEGORIES = ("read", "workspace_write", "execute_workspace", "network",
              "workspace_install", "host_privileged", "destructive",
              "disk", "firmware", "credential", "external_publish")

READ_TOOLS = {
    "list_files", "search_code", "search", "read_file", "read_document",
    "git_status", "git_diff", "git_log", "tool_discovery", "diagnose",
    "adb_audit", "verify_task", "detect_capabilities", "memory_search",
    "list_skills",
}
WRITE_TOOLS = {"write_file", "edit_file", "patch_file", "create_artifact",
               "run_check", "git_commit"}
EXEC_TOOLS = {"run_python", "run_tests", "run_build", "run_command",
              "run_console"}
NETWORK_TOOLS = {"install_dependencies", "web_research", "fetch_url",
                 "browser_automation"}
APPROVAL_CATEGORIES = {"network", "host_privileged", "destructive", "disk",
                       "firmware", "credential", "external_publish"}
DISABLED_UNLESS_ENABLED = {"disk", "firmware"}

# Tool -> (category, idempotent). Unknown tools are denied.
TOOL_POLICY = {
    "list_files": ("read", True),
    "search_code": ("read", True),
    "search": ("read", True),
    "read_file": ("read", True),
    "read_document": ("read", True),
    "git_status": ("read", True),
    "git_diff": ("read", True),
    "git_log": ("read", True),
    "git_commit": ("workspace_write", False),
    "tool_discovery": ("read", True),
    "verify_task": ("read", True),
    "detect_capabilities": ("read", True),
    "memory_search": ("read", True),
    "list_skills": ("read", True),
    "write_file": ("workspace_write", True),
    "edit_file": ("workspace_write", False),
    "patch_file": ("workspace_write", False),
    "create_artifact": ("workspace_write", True),
    "run_check": ("execute_workspace", True),
    "run_python": ("execute_workspace", False),
    "run_tests": ("execute_workspace", True),
    "run_build": ("execute_workspace", False),
    "run_command": ("execute_workspace", False),
    "run_console": ("execute_workspace", False),
    "diagnose": ("read", True),
    "adb_audit": ("read", True),
    "install_dependencies": ("workspace_install", False),
    "install_capability": ("workspace_install", False),
    "web_research": ("network", True),
    "fetch_url": ("network", True),
    "browser_automation": ("network", False),
    "ssh_run": ("host_privileged", False),
    "delegate_task": ("execute_workspace", False),
}

_DESTRUCTIVE_RE = re.compile(
    r"\b(rm\s+-rf|mkfs|dd\s+if=|shred|wipe|format\s+[a-z]:|del\s+/[sq]|"
    r"Remove-Item.*-Recurse|drop\s+table)\b", re.IGNORECASE)
_DISK_RE = re.compile(
    r"\b(fdisk|parted|sgdisk|diskpart|blkdiscard|nvme\s+format|"
    r"fastboot\s+flash|dd\s+.*of=/dev/)\b", re.IGNORECASE)
_FIRMWARE_RE = re.compile(
    r"\b(flashrom|fwupdmgr\s+update|fastboot\s+flash|heimdall|"
    r"esptool.*write_flash|rkdeveloptool)\b", re.IGNORECASE)
_CREDENTIAL_RE = re.compile(
    r"(\.env\b|identity\.dat|id_rsa|id_ed25519|\.pem\b|\.key\b|"
    r"credentials|secret)", re.IGNORECASE)
_PUBLISH_RE = re.compile(
    r"\b(git\s+push|gh\s+release|wrangler\s+pages\s+deploy|"
    r"twine\s+upload|npm\s+publish|docker\s+push)\b", re.IGNORECASE)
_INSTALL_RE = re.compile(
    r"\b(pip\s+install|pip3\s+install|npm\s+install|apt(-get)?\s+install|"
    r"brew\s+install|cargo\s+install|go\s+install)\b", re.IGNORECASE)


class CapabilityProfile:
    """Operator-supplied capability ceiling for a job.

    Built only from operator config/env/CLI — never from model
    output or project files.
    """

    def __init__(self, allow_host_diagnostics=False, allow_network=False,
                 allow_install=False, allow_workspace_install=True,
                 allow_ssh=False,
                 allow_host_privileged=False, allow_destructive=False,
                 allow_disk=False, allow_firmware=False,
                 allow_credential=False, allow_external_publish=False,
                 allow_private_data_external=False,
                 allow_escalation=False, max_depth=2):
        self.allow_host_diagnostics = bool(allow_host_diagnostics)
        self.allow_network = bool(allow_network)
        self.allow_install = bool(allow_install)
        # Workspace-local capability installs (pinned downloads /
        # venv into the job tool directory) are autonomous by
        # default: they never write outside the job directory and
        # every artifact is checksum-verified against a pin in
        # capabilities.py. Host installs stay approval-gated.
        self.allow_workspace_install = bool(allow_workspace_install)
        self.allow_ssh = bool(allow_ssh)
        self.allow_host_privileged = bool(allow_host_privileged)
        self.allow_destructive = bool(allow_destructive)
        self.allow_disk = bool(allow_disk)
        self.allow_firmware = bool(allow_firmware)
        self.allow_credential = bool(allow_credential)
        self.allow_external_publish = bool(allow_external_publish)
        self.allow_private_data_external = bool(allow_private_data_external)
        self.allow_escalation = bool(allow_escalation)
        self.max_depth = int(max_depth)

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        known = {k: v for k, v in data.items()
                 if k in cls.__init__.__code__.co_varnames}
        return cls(**known)

    def to_dict(self):
        return {k: getattr(self, k) for k in (
            "allow_host_diagnostics", "allow_network", "allow_install",
            "allow_workspace_install",
            "allow_ssh", "allow_host_privileged", "allow_destructive",
            "allow_disk", "allow_firmware", "allow_credential",
            "allow_external_publish", "allow_private_data_external",
            "allow_escalation", "max_depth")}

    def intersect(self, other):
        """Child profile: never greater than either parent."""
        mine, theirs = self.to_dict(), other.to_dict()
        out = {}
        for key, value in mine.items():
            if key == "max_depth":
                out[key] = min(value, theirs[key])
            else:
                out[key] = bool(value and theirs[key])
        return CapabilityProfile.from_dict(out)

    def category_enabled(self, category):
        return {
            "disk": self.allow_disk,
            "firmware": self.allow_firmware,
            "destructive": self.allow_destructive,
            "host_privileged": self.allow_host_privileged or self.allow_ssh,
            "credential": self.allow_credential,
            "external_publish": self.allow_external_publish,
            "network": self.allow_network or self.allow_install,
        }.get(category, True)


def _command_text(args):
    parts = []
    for key in ("command", "argv", "packages", "script", "code"):
        value = (args or {}).get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple)):
            parts.append(" ".join(str(v) for v in value))
    return " ".join(parts)


def classify(tool, args=None):
    """Return (category, idempotent, target)."""
    args = args or {}
    if tool not in TOOL_POLICY:
        return "host_privileged", False, str(tool)
    category, idempotent = TOOL_POLICY[tool]
    text = _command_text(args)
    target = str(args.get("path") or args.get("host_id") or
                 args.get("url") or args.get("serial") or
                 args.get("capability") or "")
    if tool in ("install_capability", "install_dependencies"):
        # Scope decides: workspace installs stay inside the job
        # directory (pinned + checksum-verified); host installs
        # modify the system and are approval-gated.
        scope = str(args.get("scope") or "workspace").lower()
        if scope == "host":
            category = "host_privileged"
        elif scope == "workspace":
            category = "workspace_install"
        else:
            category = "host_privileged"
    if tool in ("run_command", "run_console", "run_python", "run_build",
                "run_tests"):
        if _DISK_RE.search(text):
            category = "disk"
        elif _FIRMWARE_RE.search(text):
            category = "firmware"
        elif _DESTRUCTIVE_RE.search(text):
            category = "destructive"
        elif _PUBLISH_RE.search(text):
            category = "external_publish"
        elif _INSTALL_RE.search(text):
            category = "network"
        elif _CREDENTIAL_RE.search(text):
            category = "credential"
    if tool in ("read_file", "read_document", "write_file", "edit_file",
                "patch_file", "create_artifact"):
        if _CREDENTIAL_RE.search(str(args.get("path") or "")):
            category = "credential"
    if tool == "diagnose" and args.get("check") in (
            "cpu", "memory", "build", "partitions", "kernel", "mounts",
            "adb_devices", "gpu"):
        category = "read"
    return category, idempotent, target


def canonical_digest(tool, args, job_id, target=""):
    payload = {"tool": tool, "args": args or {}, "job_id": job_id,
               "target": target or ""}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Decision:
    def __init__(self, allowed, needs_approval, category, reason,
                 digest="", idempotent=False, target=""):
        self.allowed = allowed
        self.needs_approval = needs_approval
        self.category = category
        self.reason = reason
        self.digest = digest
        self.idempotent = idempotent
        self.target = target

    def to_dict(self):
        return {"allowed": self.allowed,
                "needs_approval": self.needs_approval,
                "category": self.category, "reason": self.reason,
                "digest": self.digest, "idempotent": self.idempotent,
                "target": self.target}


def authorize(tool, args, job_id, profile, store=None, approval_id=None,
              isolation="restricted_subprocess"):
    """Decide whether one proposed action may run.

    With ``approval_id`` the stored approval is consumed (one-use,
    digest/job/target/expiry bound) and the action is allowed only
    if consumption succeeds. Without it, approval-category actions
    return needs_approval=True so the runtime can pause the job.
    """
    profile = profile or CapabilityProfile()
    category, idempotent, target = classify(tool, args)
    digest = canonical_digest(tool, args, job_id, target)
    if tool not in TOOL_POLICY:
        return Decision(False, False, category,
                        "unknown tool denied: %s" % tool, digest,
                        idempotent, target)
    if tool == "diagnose" and not profile.allow_host_diagnostics:
        return Decision(False, False, category,
                        "host diagnostics not enabled by operator",
                        digest, idempotent, target)
    if tool == "adb_audit" and not profile.allow_host_diagnostics:
        return Decision(False, False, category,
                        "device diagnostics not enabled by operator",
                        digest, idempotent, target)
    # Host installs (pip into the host interpreter, system package
    # installs) gate on the operator's allow_install flag plus a
    # consumed approval. Their argv is fixed by the harness (never
    # model-chosen), and a package manager cannot run inside the
    # workspace sandbox — the approval is the control, so these
    # two tools are exempt from the category enablement and
    # bubblewrap fail-closed rules below (like ssh_run).
    host_install = tool in ("install_dependencies", "install_capability") \
        and category == "host_privileged"
    if host_install and not profile.allow_install:
        return Decision(False, False, category,
                        "host installation not enabled by operator "
                        "(allow_install profile flag)",
                        digest, idempotent, target)
    if category == "workspace_install":
        # Autonomous only inside the job directory with pinned,
        # checksum-verified artifacts (enforced in capabilities.py).
        if not profile.allow_workspace_install:
            return Decision(False, False, category,
                            "workspace installs disabled by operator profile",
                            digest, idempotent, target)
        return Decision(True, False, category,
                        "auto-allowed workspace-local install "
                        "(pinned + checksum-verified, job directory only)",
                        digest, idempotent, target)
    if tool == "ssh_run" and not profile.allow_ssh:
        return Decision(False, False, category,
                        "SSH execution not enabled by operator",
                        digest, idempotent, target)
    if category in DISABLED_UNLESS_ENABLED and not host_install \
            and not profile.category_enabled(category):
        return Decision(False, False, category,
                        "%s actions are disabled unless the operator profile enables them" % category,
                        digest, idempotent, target)
    if category in ("host_privileged", "destructive") and isolation != "bubblewrap" \
            and tool not in ("ssh_run",) and not host_install:
        # Fail closed: a restricted subprocess is not an OS sandbox.
        # SSH is gated by stored-host + approval instead (it runs on
        # the operator's chosen host, not this one).
        return Decision(False, False, category,
                        "no OS sandbox available; %s action fails closed" % category,
                        digest, idempotent, target)
    if category in APPROVAL_CATEGORIES or tool == "ssh_run":
        if approval_id and store is not None:
            ok, reason = store.consume_approval(
                approval_id, digest, job_id=job_id, target=target)
            return Decision(ok, False, category,
                            reason if ok else "approval rejected: " + reason,
                            digest, idempotent, target)
        if store is not None:
            existing = store.find_approval(job_id, digest)
            if existing and existing["status"] == "approved":
                ok, reason = store.consume_approval(
                    existing["id"], digest, job_id=job_id, target=target)
                return Decision(ok, False, category,
                                reason if ok else "approval rejected: " + reason,
                                digest, idempotent, target)
        return Decision(False, True, category,
                        "%s action requires operator approval" % category,
                        digest, idempotent, target)
    return Decision(True, False, category, "auto-allowed scoped action",
                    digest, idempotent, target)


# ---- path confinement -------------------------------------------------

def confined_path(root, rel, must_exist=False):
    """Resolve ``rel`` inside ``root`` or raise ValueError.

    Rejects absolute paths, ``..``, drive/colon forms, and any
    symlinked component (parents included) — symlinked parents are
    never followed. Windows reparse points surface as symlinks to
    os.path.islink on CPython, so the same check covers them.
    """
    root = os.path.abspath(str(root))
    if not isinstance(rel, str) or not rel:
        raise ValueError("empty path")
    if "\\" in rel and os.name != "nt":
        # Treat backslash as a separator attempt on POSIX too.
        rel = rel.replace("\\", "/")
    if os.path.isabs(rel) or re.match(r"^[A-Za-z]:", rel) or rel.startswith("//"):
        raise ValueError("path escapes workspace: %r" % rel)
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("path escapes workspace: %r" % rel)
    if not parts:
        return root
    current = root
    for part in parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError("symlink not permitted in path: %r" % rel)
    full = os.path.normpath(os.path.join(root, *parts))
    if os.path.commonpath([full, root]) != root:
        raise ValueError("path escapes workspace: %r" % rel)
    # Final belt: the resolved real path must stay inside the
    # resolved root (covers hard-to-see reparse/symlink cases).
    real_root = os.path.realpath(root)
    real_full = os.path.realpath(full)
    if os.path.commonpath([real_full, real_root]) != real_root and real_full != real_root:
        raise ValueError("path escapes workspace: %r" % rel)
    if must_exist and not os.path.exists(full):
        raise FileNotFoundError("no such file: %r" % rel)
    return full


# ---- secret redaction ---------------------------------------------------

_SECRET_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-orca-[A-Za-z0-9_\-]{4,}"),
    re.compile(r"\bnvapi-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd|private[_-]?key)\b(\s*[:=]\s*)(\S+)"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),  # JWT-ish
]
_ENV_SECRET_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)


def collect_env_secrets(env=None):
    env = os.environ if env is None else env
    secrets = []
    for key, value in env.items():
        if _ENV_SECRET_RE.search(key) and isinstance(value, str) and len(value) >= 6:
            secrets.append(value)
    return secrets


def redact_text(text, secrets=None):
    """Redact known secret values and secret-shaped strings.

    Applied to tool outputs, logs, receipts, and loaded guidance
    before any of them reach the model or durable records, so a
    planted dummy secret in a prompt-injected file cannot leak.
    """
    if text is None:
        return ""
    out = str(text)
    for secret in list(secrets or []) + collect_env_secrets():
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        def _sub(m):
            if m.lastindex and m.lastindex >= 3:
                return m.group(1) + m.group(2) + "[REDACTED]"
            if m.lastindex and m.lastindex >= 1 and m.group(1):
                return m.group(1) + "[REDACTED]"
            return "[REDACTED]"
        out = pattern.sub(_sub, out)
    return out


def redact_value(value, secrets=None):
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        return {k: redact_value(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v, secrets) for v in value]
    return value
