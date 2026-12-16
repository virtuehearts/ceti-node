"""Objective -> task graph.

Planning asks the provider for a JSON task graph; any failure
(malformed JSON, invalid dependencies, provider error) falls back
deterministically to a single task. Job-level acceptance criteria
are attached to the final task when the plan carries none, so
verification always has an independent check to run when the
operator supplied one.

On top of the model plan sits a deterministic prerequisite pass:
the harness detects every setup step a mission needs — host/GPU
detection, capability detection, capability installation, device
detection, hardware audit — and guarantees those steps are in the
graph even when the model omits them. Prerequisite tasks carry a
``kind`` the runtime executes deterministically (no model call),
each with independently verifiable criteria. The model still does
the creative decomposition; completeness no longer depends on it.
"""
import json
import re

# Mission signal -> capabilities the mission will need. Matching is
# deterministic keyword analysis over the goal + criteria text.
_CAPABILITY_SIGNALS = (
    ("adb", ("adb", "android", "tablet", "hipstreet", "phone",
             "usb device", "attached device", "smartphone")),
    ("arm_cross_gcc", ("arm", "sunxi", "allwinner", "a13", "cross-compile",
                       "cross compile", "u-boot", "uboot", "kernel")),
    ("dtc", ("device tree", "devicetree", "dtb", "sunxi", "allwinner")),
    ("mkimage", ("u-boot", "uboot", "bootable image", "boot image",
                 "kernel image")),
    ("make", ("compile", "build", "kernel", "makefile", "make ")),
    ("gcc", ("compile", "c code", "c++", "gcc", "kernel", "native build")),
    ("qemu_arm", ("qemu", "emulat", "boot test", "virtual machine")),
    ("node", ("node.js", "nodejs", "npm", "javascript", "typescript")),
    ("pip", ("pip install", "python package", "pypi")),
    ("git", ("git ", "repository", "repo ", "clone", "commit")),
    ("playwright", ("browser", "web page", "webpage", "screenshot",
                    "playwright")),
    ("nvidia_smi", ("gpu", "cuda", "rtx", "nvidia", "vram")),
)

_TABLET_SIGNALS = ("tablet", "hipstreet", "android", "adb", "phone",
                   "attached device", "usb device")
_BUILD_SIGNALS = ("kernel", "compile", "build", "image", "rootfs",
                  "alpine", "linux for", "operating system", "os for")

# Deterministic prerequisite task kinds executed by the runtime
# without a model call.
DETERMINISTIC_KINDS = ("detect_host", "ensure_capability",
                       "detect_tablet", "adb_audit")


def _mission_text(goal, criteria=None):
    parts = [str(goal or "")]
    for criterion in criteria or []:
        if isinstance(criterion, dict):
            parts.append(json.dumps(criterion, default=str))
        else:
            parts.append(str(criterion))
    return " ".join(parts).lower()


def _installable(name):
    """True when the harness has any install path for a capability.

    Detection-only capabilities (e.g. nvidia_smi, which ships with
    the GPU driver) have no install path: the detect_host step
    probes and records them, and no ensure step is generated —
    an ensure step that can never succeed would fail every
    mission on a host without that hardware.
    """
    from . import capabilities as _capabilities
    cap = _capabilities.get(name)
    if cap is None:
        return False
    if cap.install_kind() == "venv":
        return True
    if cap.download_spec() is not None:
        return True
    return _capabilities.host_recipe_available(cap)


def required_capabilities(goal, criteria=None):
    """Capabilities this mission needs, detected deterministically."""
    text = _mission_text(goal, criteria)
    needed = []
    for name, signals in _CAPABILITY_SIGNALS:
        if any(signal in text for signal in signals):
            needed.append(name)
    # Python is needed whenever the mission executes code or tests.
    if any(s in text for s in ("python", "test", "script", "code")):
        if "python" not in needed:
            needed.append("python")
    return [name for name in needed if _installable(name)]


def _prereq(task_id, title, description, depends_on, criteria,
            kind="", capability=""):
    from .verifier import normalize_criteria
    return {"id": task_id, "title": title, "description": description,
            "depends_on": list(depends_on),
            "criteria": normalize_criteria(criteria),
            "complexity": "normal", "kind": kind,
            "capability": capability}


def prerequisite_tasks(goal, criteria=None):
    """Deterministic setup steps for this mission, in order.

    Always: host detection. Then one ensure-capability step per
    required capability (detect → install if missing → verify).
    Tablet missions add device detection + read-only audit, plus
    scaffold model tasks for board identification, sunxi/U-Boot
    research, kernel/rootfs build, and the bootable image — so
    the full engineering chain exists even if the model plan is
    thin. Scaffold tasks are model tasks (kind="") with file
    criteria; the model does that work with tools.
    """
    text = _mission_text(goal, criteria)
    needed = required_capabilities(goal, criteria)
    tasks = []
    tasks.append(_prereq(
        "prereq-detect-host", "Detect host environment",
        "Probe the host CPU, memory, GPU (when host diagnostics are "
        "enabled), and required tool capabilities. Write "
        "artifacts/host-report.json from probe evidence.",
        [], [{"type": "file_exists", "path": "artifacts/host-report.json"}],
        kind="detect_host"))
    prev = "prereq-detect-host"
    tablet = any(s in text for s in _TABLET_SIGNALS)
    # ADB first for tablet missions so device steps can run.
    ordered = list(needed)
    if tablet and "adb" in ordered:
        ordered.remove("adb")
        ordered.insert(0, "adb")
    for name in ordered:
        tid = "prereq-ensure-%s" % name
        tasks.append(_prereq(
            tid, "Ensure capability: %s" % name,
            "Detect %s; if missing, install it (workspace-local "
            "pinned download/venv when available, host install via "
            "approval otherwise) and re-probe until present." % name,
            [prev], [{"type": "capability_present", "capability": name}],
            kind="ensure_capability", capability=name))
        prev = tid
    if tablet:
        tasks.append(_prereq(
            "prereq-detect-tablet", "Detect attached tablet (USB/ADB)",
            "List ADB devices and record the result in "
            "artifacts/tablet-detection.json. An empty device list "
            "is a valid recorded outcome, not a failure to hide.",
            [prev],
            [{"type": "file_exists",
              "path": "artifacts/tablet-detection.json"}],
            kind="detect_tablet"))
        prev = "prereq-detect-tablet"
        tasks.append(_prereq(
            "prereq-adb-audit", "Read-only ADB hardware audit",
            "Run the read-only ADB audit on the detected serial "
            "(build, model, CPU, memory, partitions, kernel) and "
            "write artifacts/adb-audit.md. With no device attached, "
            "the report states that plainly and lists the physical "
            "steps still needed.",
            [prev],
            [{"type": "file_exists", "path": "artifacts/adb-audit.md"}],
            kind="adb_audit"))
        prev = "prereq-adb-audit"
        scaffold = [
            ("scaffold-board-id", "Identify tablet board and drivers",
             "From the audit evidence (or its recorded absence), "
             "identify the motherboard, SoC, DRAM, display, touch, "
             "Wi-Fi, audio, and PMIC, and the drivers each needs. "
             "Write artifacts/board-identification.md separating "
             "verified facts from assumptions.",
             "artifacts/board-identification.md"),
            ("scaffold-sunxi-research",
             "Research Linux-sunxi and U-Boot compatibility",
             "Research mainline Linux-sunxi and U-Boot support for "
             "the identified SoC/board (defconfigs, device trees, "
             "FEL boot path) and write artifacts/sunxi-research.md "
             "with sources.",
             "artifacts/sunxi-research.md"),
            ("scaffold-kernel-rootfs", "Build kernel and root filesystem",
             "Establish the isolated cross-compilation environment "
             "and build a compatible kernel + root filesystem where "
             "supported. Write artifacts/kernel-build.md with the "
             "exact commands, artifact hashes, and any blockers.",
             "artifacts/kernel-build.md"),
            ("scaffold-alpine-image", "Produce Alpine microSD image plan",
             "Produce a reproducible bootable Alpine Linux microSD "
             "image (or, without hardware, the verified image plan "
             "with recovery instructions) and write "
             "artifacts/alpine-image.md. Never write physical media "
             "without explicit operator authorization.",
             "artifacts/alpine-image.md"),
        ]
        for tid, title, description, path in scaffold:
            tasks.append(_prereq(
                tid, title, description, [prev],
                [{"type": "file_exists", "path": path}]))
            prev = tid
    return tasks


def _duplicates_prereq(title, prereqs, goal=""):
    """True when a model task restates a guaranteed setup step."""
    t = title.lower()
    prereq_kinds = {p.get("kind") for p in prereqs}
    prereq_caps = {p.get("capability") for p in prereqs}
    if "detect_host" in prereq_kinds and "detect" in t and any(
            k in t for k in ("host", "gpu", "environment", "hardware")):
        return True
    if "detect_tablet" in prereq_kinds and "detect" in t and any(
            k in t for k in ("tablet", "device", "usb")):
        return True
    if "adb_audit" in prereq_kinds and "audit" in t:
        return True
    if "ensure_capability" in prereq_kinds and any(
            k in t for k in ("install", "ensure", "set up", "setup")) and \
            any(cap and cap.split("_")[0] in t for cap in prereq_caps):
        return True
    # Generic setup/configuration tasks ("Device setup and
    # configuration", "Environment setup") restate harness
    # territory: host/capability setup is guaranteed by the
    # prerequisite chain. Drop them unless the goal itself is
    # about configuring a device or environment.
    goal_text = str(goal or "").lower()
    goal_is_setup = any(k in goal_text for k in (
        "tablet", "device", "hardware", "configure", "setup",
        "set up", "install"))
    if not goal_is_setup and any(k in t for k in (
            "device setup", "environment setup", "system setup",
            "setup and configuration", "setup & configuration",
            "configure the environment", "configure environment",
            "host setup", "initial setup")):
        return True
    # Scaffold duplicates (tablet chain guarantees).
    scaffold_ids = {p["id"] for p in prereqs}
    if "scaffold-board-id" in scaffold_ids and "board" in t and \
            ("identif" in t or "driver" in t):
        return True
    if "scaffold-sunxi-research" in scaffold_ids and (
            "sunxi" in t or ("u-boot" in t and "research" in t)):
        return True
    if "scaffold-kernel-rootfs" in scaffold_ids and "kernel" in t and \
            any(k in t for k in ("build", "rootfs", "compile")):
        return True
    if "scaffold-alpine-image" in scaffold_ids and "alpine" in t and \
            "image" in t:
        return True
    return False


def _merge_prerequisites(model_tasks, goal, criteria=None):
    """Prerequisites first; model tasks depend on the setup chain.

    Model tasks that restate a guaranteed setup/scaffold step are
    dropped so the graph has each step once. Remaining model tasks
    keep their relative order and dependencies, re-rooted onto the
    last prerequisite.
    """
    prereqs = prerequisite_tasks(goal, criteria)
    if not model_tasks:
        return prereqs
    kept = [t for t in model_tasks
            if not _duplicates_prereq(t["title"], prereqs, goal)]
    if not kept:
        return prereqs
    last_prereq = prereqs[-1]["id"] if prereqs else None
    kept_ids = {t["id"] for t in kept}
    for task in kept:
        deps = [d for d in task["depends_on"] if d in kept_ids]
        if not deps and last_prereq:
            deps = [last_prereq]
        task["depends_on"] = deps
        task.setdefault("kind", "")
        task.setdefault("capability", "")
    return prereqs + kept


def _extract_json(text):
    if not text:
        return None
    text = str(text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _validate_plan(raw):
    if not isinstance(raw, dict):
        return None
    tasks = raw.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return None
    ids = []
    out = []
    for i, task in enumerate(tasks[:12]):
        if not isinstance(task, dict):
            return None
        title = str(task.get("title") or "").strip()
        if not title:
            return None
        task_id = str(task.get("id") or "task-%d" % (i + 1))
        depends = task.get("depends_on") or []
        if not isinstance(depends, list):
            return None
        depends = [str(d) for d in depends]
        if any(d not in ids for d in depends):
            return None
        criteria = task.get("acceptance_criteria") or task.get("criteria") or []
        if not isinstance(criteria, list):
            criteria = []
        from .verifier import normalize_criteria
        criteria = normalize_criteria(criteria)
        out.append({"id": task_id, "title": title[:300],
                    "description": str(task.get("description") or "")[:2000],
                    "depends_on": depends, "criteria": criteria,
                    "complexity": str(task.get("complexity") or "normal")})
        ids.append(task_id)
    return out


def fallback_plan(goal, criteria=None):
    from .verifier import normalize_criteria
    return [{"id": "task-1", "title": str(goal)[:300] or "Complete the objective",
             "description": str(goal), "depends_on": [],
             "criteria": normalize_criteria(criteria), "complexity": "normal",
             "kind": "", "capability": ""}]


def _attach_job_criteria(tasks, criteria):
    """Merge job-level acceptance criteria into the last model task.

    The operator's acceptance criteria are the job's definition
    of done: they are always verified, appended to the last model
    task's own criteria (exact duplicates removed). Prerequisite
    tasks carry their own setup criteria and never swallow the
    job's acceptance check.
    """
    if not criteria:
        return tasks
    from .verifier import normalize_criteria
    model_tasks = [t for t in tasks if not t.get("kind")]
    if not model_tasks:
        return tasks
    target = model_tasks[-1]
    existing = {json.dumps(c, sort_keys=True, default=str)
                for c in target["criteria"]}
    for criterion in normalize_criteria(criteria):
        key = json.dumps(criterion, sort_keys=True, default=str)
        if key not in existing:
            target["criteria"].append(criterion)
            existing.add(key)
    return tasks


def plan_objective(goal, provider_complete=None, excerpts_text="",
                   criteria=None):
    """Return (tasks, source) where source is 'provider'/'fallback'.

    The deterministic prerequisite pass runs on both paths: setup
    steps (host detection, capability detection/installation,
    device detection, audit) are guaranteed in the graph even
    when the model plan omits them.
    """
    if provider_complete is not None:
        prompt = (
            "Plan this objective as a JSON task graph. Reply with JSON "
            "only: {\"tasks\": [{\"id\": \"task-1\", \"title\": \"...\", "
            "\"description\": \"...\", \"depends_on\": [], "
            "\"acceptance_criteria\": [{\"type\": \"file_contains\", "
            "\"path\": \"...\", \"text\": \"...\"}], \"complexity\": "
            "\"normal\"}]}. Dependencies must reference earlier task ids. "
            "Host detection, tool detection/installation, and device "
            "setup steps are added automatically by the harness — plan "
            "only the mission work itself. "
            "Objective: %s\nTargeted excerpts:\n%s" % (goal, excerpts_text[:4000]))
        try:
            result = provider_complete({
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 1024, "temperature": 0.0,
                "has_private_data": bool(excerpts_text),
                "complexity": "normal", "failures": 0})
            message = result.get("message") if isinstance(result, dict) else None
            content = (message or {}).get("content") if message else None
            tasks = _validate_plan(_extract_json(content))
            if tasks:
                tasks = _merge_prerequisites(tasks, goal, criteria)
                return _attach_job_criteria(tasks, criteria), "provider"
        except Exception:
            pass
    tasks = _merge_prerequisites(fallback_plan(goal, criteria),
                                 goal, criteria)
    return tasks, "fallback"


def topological_order(tasks):
    """Tasks in dependency order; raises ValueError on a cycle."""
    by_id = {}
    for task in tasks:
        by_id[task["id"]] = task
    ordered = []
    seen = set()
    visiting = set()

    def visit(task):
        tid = task["id"]
        if tid in seen:
            return
        if tid in visiting:
            raise ValueError("task dependency cycle at %s" % tid)
        visiting.add(tid)
        for dep in task.get("depends_on") or []:
            if dep not in by_id:
                raise ValueError("unknown task dependency: %s" % dep)
            visit(by_id[dep])
        visiting.discard(tid)
        seen.add(tid)
        ordered.append(task)

    for task in tasks:
        visit(task)
    return ordered
