"""Live local-inference detection and telemetry (Phase A.1, sections 1-2).

This module is the honest-measurement layer for the code console:
it reports what is *actually* running on this box — llama.cpp chat /
embedding servers, Ollama, GPU backends, process memory — and probes
OpenAI-compatible endpoints for real capabilities (tool calling,
context limit, latency). Nothing here fabricates a number: anything
that cannot be measured comes back as ``None`` with a reason string.

Coordinator wiring (console_bridge / web / UI) should call:

- ``detect_llama_server()`` -> llama binary/build + chat/embed state
  (``not_installed`` | ``installed_not_running`` | ``running``). A
  server counts as running only after a successful ``/health`` (or
  ``/props``) probe; a pid file alone never proves it.
- ``gpu_backends()`` -> NVIDIA / Vulkan / CUDA / CPU snapshot.
- ``service_health()`` -> chat + embed + Ollama with per-service
  ``fix`` hints and an overall ``ready`` flag (ready requires both
  required services: chat and embed).
- ``ensure_local_inference(authorized=...)`` -> starts the configured
  local chat+embed servers via ``hub.servers.ensure_servers`` only
  when the operator authorized autostart; otherwise explains how to
  enable it and starts nothing. ``autostart_authorized()`` reads the
  ``CETI_AUTOSTART_LOCAL=1`` operator setting.
- ``model_capabilities(base, model, key_env="")`` -> cheap capability
  probe of one OpenAI-compatible endpoint (tool calling verified /
  text / unsupported, context limit, latency, classified errors).
- ``stream_metrics(base, model, messages, key_env="")`` -> streaming
  completion with measured time-to-first-token, prompt time (llama
  ``timings`` when present), decode tok/s, usage.
- ``runtime_memory()`` -> this process's RSS + system RAM.

Credential rules (same as router.py): keys are read from the
environment by *name* (``key_env``) at call time only, sent only to
the probed endpoint, never logged, never returned, and credentialed
requests never follow redirects. Loopback requests bypass any proxy
environment (the sandbox egress proxy cannot reach 127.0.0.1).

Stdlib only. Every probe accepts injectable seams (``runner``,
``which``, ``finder``, ``ensure_fn`` ...) so tests run hermetically
against fake local HTTP servers with no GPU and no network.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import config as _config

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
_TOOL_NAME = "ceti_ping"


# ---------------------------------------------------------------------------
# HTTP plumbing (proxy-safe for loopback, no redirects, key never echoed)
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _is_loopback_host(host):
    return (host or "").lower() in _LOOPBACK_HOSTS


def _opener_for(url):
    """Loopback must bypass proxy env vars; external hosts use them."""
    host = urllib.parse.urlsplit(url).hostname
    if _is_loopback_host(host):
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(), _NoRedirect())


def _sanitize(text, key=""):
    text = str(text or "")
    if key:
        text = text.replace(key, "[redacted]")
    return text[:300]


def _classify_exception(exc):
    """Transport exception -> (error_kind, safe message)."""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout", "request timed out"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)) or \
                "timed out" in str(reason).lower():
            return "timeout", "request timed out"
        return "unreachable", "endpoint unreachable (%s)" % type(
            reason or exc).__name__
    if isinstance(exc, (ConnectionError, OSError)):
        return "unreachable", "endpoint unreachable (%s)" % type(exc).__name__
    return "unreachable", "request failed (%s)" % type(exc).__name__


def _api_key(key_env):
    return os.environ.get(key_env, "") if key_env else ""


def _http_json(method, url, timeout, key="", payload=None):
    """One JSON HTTP call. Returns {status, data, error_kind, error,
    latency_s}; status is None on transport failure. Never raises
    for network/HTTP problems and never echoes the key."""
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    started = time.perf_counter()
    try:
        with _opener_for(url).open(req, timeout=timeout) as r:
            body = r.read(4_000_000)
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            body = e.read(200_000)
        except Exception:
            body = b""
        parsed = _parse_json(body)
        return {"status": status, "data": parsed,
                "error_kind": _http_error_kind(status),
                "error": _error_message(status, parsed, key),
                "latency_s": round(time.perf_counter() - started, 4)}
    except Exception as e:
        kind, message = _classify_exception(e)
        return {"status": None, "data": None, "error_kind": kind,
                "error": message,
                "latency_s": round(time.perf_counter() - started, 4)}
    return {"status": status, "data": _parse_json(body),
            "error_kind": None, "error": None,
            "latency_s": round(time.perf_counter() - started, 4)}


def _parse_json(body):
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _http_error_kind(status):
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "model_missing"
    return "http"


def _error_message(status, parsed, key=""):
    detail = ""
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            detail = str(err.get("message") or err.get("type") or "")
        elif isinstance(err, str):
            detail = err
        elif parsed.get("message"):
            detail = str(parsed["message"])
    message = "HTTP %s" % status
    if detail:
        message += ": " + _sanitize(detail, key)
    return message


# ---------------------------------------------------------------------------
# llama.cpp server detection
# ---------------------------------------------------------------------------

def _pid_alive(pid):
    """True when the pid exists. (Alive != healthy; health decides.)"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid],
                capture_output=True, text=True, timeout=10)
            return str(pid) in (out.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_pid(port, pid_dir=None):
    """Pid from the servers.py pid file (server-<port>.pid), or None
    when the file is missing/unreadable or the pid is dead."""
    path = os.path.join(pid_dir or _config.data_dir(),
                        "server-%d.pid" % port)
    try:
        with open(path, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except Exception:
        return None
    return pid if _pid_alive(pid) else None


def _props_fields(props):
    """(model_basename, n_ctx) from a llama.cpp /props payload."""
    if not isinstance(props, dict):
        return None, None
    model = None
    raw_path = props.get("model_path") or props.get("model_alias") \
        or props.get("model")
    if isinstance(raw_path, str) and raw_path:
        model = os.path.basename(raw_path.replace("\\", "/")) or raw_path
    n_ctx = None
    candidates = [props.get("n_ctx")]
    for section in ("default_generation_settings", "generation_settings",
                    "params"):
        sub = props.get(section)
        if isinstance(sub, dict):
            candidates.append(sub.get("n_ctx"))
            params = sub.get("params")
            if isinstance(params, dict):
                candidates.append(params.get("n_ctx"))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) \
                and value > 0:
            n_ctx = value
            break
    return model, n_ctx


def _probe_llama_port(port, timeout=2.0, pid_dir=None):
    """Health + /props for one llama port. healthy only on a real
    successful probe (HTTP 200 from /health or /props)."""
    base = "http://127.0.0.1:%d" % port
    health = _http_json("GET", base + "/health", timeout)
    props = _http_json("GET", base + "/props", timeout)
    healthy = health["status"] == 200 or props["status"] == 200
    model, n_ctx = _props_fields(props["data"]) \
        if props["status"] == 200 else (None, None)
    return {"port": port, "url": base, "healthy": healthy,
            "model": model, "n_ctx": n_ctx,
            "pid": _read_pid(port, pid_dir),
            "health_status": health["status"],
            "error": None if healthy else (health["error"]
                                           or props["error"])}


def detect_llama_server(chat_port=None, embed_port=None, timeout=2.0,
                        finder=None, build_fn=None, pid_dir=None):
    """Detect the llama.cpp server binary and chat/embed processes.

    Returns {"state", "binary", "build", "chat", "embed", "detail"}.
    state is "running" only when a /health or /props probe succeeds;
    "installed_not_running" when a usable binary exists but neither
    port answers; "not_installed" otherwise. chat/embed each carry
    {port, url, healthy, model, n_ctx, pid, health_status, error}.
    """
    if finder is None:
        from ..llama import find_server as finder
    if build_fn is None:
        from ..llama import server_build as build_fn
    chat = _probe_llama_port(
        chat_port if chat_port is not None else _config.chat_port(),
        timeout=timeout, pid_dir=pid_dir)
    embed = _probe_llama_port(
        embed_port if embed_port is not None else _config.embed_port(),
        timeout=timeout, pid_dir=pid_dir)
    try:
        binary = finder()
    except Exception:
        binary = None
    build = None
    if binary:
        try:
            build = build_fn(binary)
        except Exception:
            build = None
    if chat["healthy"] or embed["healthy"]:
        state = "running"
        detail = "llama server answering on %s" % ", ".join(
            name for name, svc in (("chat", chat), ("embed", embed))
            if svc["healthy"])
    elif binary:
        state = "installed_not_running"
        detail = "llama binary present but no server answering"
    else:
        state = "not_installed"
        detail = ("no usable llama-server binary found (missing or "
                  "below the minimum build)")
    return {"state": state, "binary": binary, "build": build,
            "chat": chat, "embed": embed, "detail": detail}


# ---------------------------------------------------------------------------
# GPU / CPU backends
# ---------------------------------------------------------------------------

def _default_runner(argv, timeout=10):
    """runner(argv, timeout) -> (returncode|None, stdout, stderr)."""
    try:
        r = subprocess.run(argv, shell=False, capture_output=True,
                           text=True, errors="replace", timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except Exception as e:
        return None, "", "%s: %s" % (type(e).__name__, e)


def _parse_int(text):
    try:
        return int(float(str(text).strip()))
    except Exception:
        return None


def _parse_nvidia_smi(text):
    """Parse one CSV row: name, util, mem.used, mem.total, driver."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5 or not parts[0]:
            return None
        return {"name": parts[0],
                "util_pct": _parse_int(parts[1]),
                "vram_used_mb": _parse_int(parts[2]),
                "vram_total_mb": _parse_int(parts[3]),
                "driver": parts[4] or None}
    return None


def _nvidia_backend(runner, which):
    exe = which("nvidia-smi")
    if not exe:
        return {"present": False,
                "reason": "nvidia-smi not found (no NVIDIA driver/GPU "
                          "visible to this process)"}
    rc, out, err = runner(
        [exe, "--query-gpu=name,utilization.gpu,memory.used,"
              "memory.total,driver_version",
         "--format=csv,noheader,nounits"], 15)
    parsed = _parse_nvidia_smi(out) if rc == 0 else None
    if parsed is None:
        reason = "nvidia-smi failed (rc=%s)" % rc
        if err and err.strip():
            reason += ": " + err.strip().splitlines()[0][:200]
        return {"present": False, "reason": reason}
    parsed["present"] = True
    return parsed


def _parse_list_devices(text):
    """Device lines from `llama serve --list-devices` output."""
    devices = []
    in_section = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("available devices"):
            in_section = True
            continue
        if not in_section:
            # Some builds print device lines without the header.
            if re.match(r"^(CUDA|Vulkan|Metal|ROCm|SYCL|BLAS|CPU)\w*\s*:",
                        stripped):
                devices.append(stripped)
            continue
        if not stripped or stripped == "(none)":
            continue
        devices.append(stripped)
    return devices


def _llama_devices(binary, runner):
    """(devices, backend, reason) from llama's own device probe."""
    if not binary:
        return [], None, "no llama binary to probe"
    from ..llama import server_args
    rc, out, err = runner(server_args(binary) + ["--list-devices"], 15)
    text = (out or "") + "\n" + (err or "")
    if rc is None:
        return [], None, "llama --list-devices could not run: %s" % (
            err.strip()[:200] or "unknown error")
    devices = _parse_list_devices(text)
    backend = None
    for dev in devices:
        low = dev.lower()
        if low.startswith("cuda"):
            backend = "cuda"
            break
        if low.startswith("vulkan"):
            backend = "vulkan"
    if devices and backend is None:
        backend = "other"
    if not devices:
        if "unknown command" in text.lower() or \
                "unknown argument" in text.lower():
            return [], None, ("this llama build does not support "
                              "--list-devices")
        return [], None, "llama --list-devices reports no devices"
    return devices, backend, None


def _vulkan_backend(runner, which, devices, devices_reason):
    exe = which("vulkaninfo")
    if exe:
        rc, out, err = runner([exe, "--summary"], 20)
        names = []
        for line in (out or "").splitlines():
            m = re.search(r"deviceName\s*=\s*(.+)$", line.strip())
            if m and m.group(1).strip() not in names:
                names.append(m.group(1).strip())
        if rc == 0 and names:
            return {"present": True, "devices": names,
                    "source": "vulkaninfo"}
        vulkan_reason = "vulkaninfo found no usable Vulkan device"
        if err and err.strip():
            vulkan_reason += ": " + err.strip().splitlines()[0][:200]
    else:
        vulkan_reason = "vulkaninfo not installed"
    vulkan_devices = [d for d in devices
                      if d.lower().startswith("vulkan")]
    if vulkan_devices:
        return {"present": True, "devices": vulkan_devices,
                "source": "llama --list-devices"}
    reason = vulkan_reason
    if devices_reason:
        reason += "; " + devices_reason
    elif devices:
        reason += "; llama lists non-Vulkan devices only"
    return {"present": False, "devices": [], "reason": reason}


def _meminfo():
    """(total_mb, free_mb, available_mb) from /proc/meminfo, or
    (total via sysconf, None, None) off-Linux. None = unmeasured."""
    total = free = available = None
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mb = round(int(parts[1]) / 1024.0, 1)
                    if parts[0] == "MemTotal:":
                        total = mb
                    elif parts[0] == "MemFree:":
                        free = mb
                    elif parts[0] == "MemAvailable:":
                        available = mb
    except OSError:
        pass
    if total is None:
        try:
            total = round(os.sysconf("SC_PHYS_PAGES")
                          * os.sysconf("SC_PAGE_SIZE") / 1048576.0, 1)
        except Exception:
            total = None
    return total, free, available


def _cpu_backend():
    cores = os.cpu_count()
    if cores is None:
        try:
            cores = len(os.sched_getaffinity(0))
        except Exception:
            cores = None
    total, free, available = _meminfo()
    return {"cores": cores, "ram_total_mb": total,
            "ram_free_mb": available if available is not None else free,
            "ram_available_mb": available}


def gpu_backends(runner=None, which=None, llama_binary=None, finder=None):
    """GPU/CPU backend snapshot. Every number is measured or None.

    Returns {"nvidia", "vulkan", "cuda", "cpu", "llama"}:
    nvidia carries name/util_pct/vram/driver when nvidia-smi works,
    else {"present": False, "reason"}; vulkan carries device names
    from vulkaninfo or llama's device list, else an honest reason;
    cuda is present iff the NVIDIA driver answers, plus the llama
    build backend ("cuda"/"vulkan"/"other"/None) when determinable;
    cpu carries core count and RAM from /proc.
    """
    runner = runner or _default_runner
    which = which or shutil.which
    nvidia = _nvidia_backend(runner, which)
    binary = llama_binary
    if binary is None:
        if finder is None:
            from ..llama import find_server as finder
        try:
            binary = finder()
        except Exception:
            binary = None
    devices, backend, devices_reason = _llama_devices(binary, runner)
    vulkan = _vulkan_backend(runner, which, devices, devices_reason)
    cuda = {"present": bool(nvidia.get("present")),
            "driver": nvidia.get("driver"),
            "llama_backend": backend,
            "llama_devices": devices}
    if not cuda["present"]:
        cuda["reason"] = ("no NVIDIA driver visible (nvidia-smi "
                          "unavailable or failed); CUDA offload is "
                          "not possible on this host")
    return {"nvidia": nvidia, "vulkan": vulkan, "cuda": cuda,
            "cpu": _cpu_backend(),
            "llama": {"binary": binary, "devices": devices,
                      "backend": backend,
                      "devices_reason": devices_reason}}


# ---------------------------------------------------------------------------
# Service health (chat / embed / ollama)
# ---------------------------------------------------------------------------

def _ollama_binary(which=None, env=None):
    env = os.environ if env is None else env
    which = which or shutil.which
    candidates = []
    if env.get("OLLAMA_BIN"):
        candidates.append(env["OLLAMA_BIN"])
    found = which("ollama")
    if found:
        candidates.append(found)
    candidates.append(os.path.join(_config.bin_dir(), "ollama"))
    candidates.append(os.path.expanduser("~/workspace/bin/ollama"))
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def ollama_status(port=11434, timeout=2.0, which=None, env=None):
    """Ollama state: running (with model names) / not_running /
    not_installed, each with a fix hint when down."""
    url = "http://127.0.0.1:%d" % port
    probe = _http_json("GET", url + "/api/tags", timeout)
    binary = _ollama_binary(which=which, env=env)
    if probe["status"] == 200 and isinstance(probe["data"], dict):
        models = []
        for entry in probe["data"].get("models") or []:
            if isinstance(entry, dict) and entry.get("name"):
                models.append(str(entry["name"]))
        return {"name": "ollama", "state": "running", "healthy": True,
                "port": port, "url": url, "binary": binary,
                "models": models, "model": models[0] if models else None,
                "fix": None, "error": None}
    if binary:
        return {"name": "ollama", "state": "not_running",
                "healthy": False, "port": port, "url": url,
                "binary": binary, "models": [], "model": None,
                "fix": ("Ollama is installed but not serving: run "
                        "`ollama serve` (set OLLAMA_MODELS if models "
                        "live outside the default dir), or ignore if "
                        "using the llama.cpp local provider"),
                "error": probe["error"]}
    return {"name": "ollama", "state": "not_installed",
            "healthy": False, "port": port, "url": url,
            "binary": None, "models": [], "model": None,
            "fix": ("Ollama is not installed; install it from "
                    "ollama.com or ignore if using the llama.cpp "
                    "local provider"),
            "error": probe["error"]}


def _llama_service(name, probe, binary):
    if probe["healthy"]:
        state, fix = "running", None
    elif binary:
        state = "not_running"
        fix = ("start via the Servers card, or enable autostart "
               "(CETI_AUTOSTART_LOCAL=1) so the console starts it")
    else:
        state = "not_installed"
        fix = ("install a current llama-server first "
               "(python -m hub doctor --install), then start via "
               "the Servers card")
    return {"name": name, "state": state, "healthy": probe["healthy"],
            "port": probe["port"], "url": probe["url"],
            "model": probe["model"], "n_ctx": probe["n_ctx"],
            "pid": probe["pid"], "fix": fix, "error": probe["error"]}


def service_health(chat_port=None, embed_port=None, ollama_port=11434,
                   timeout=2.0, finder=None, build_fn=None,
                   pid_dir=None, which=None, env=None):
    """Health of chat, embed, and Ollama with fix hints.

    ``ready`` is True only when both required services (chat and
    embed) are healthy — it never reports ready with a required
    service offline. Ollama is an optional alternative backend.
    """
    llama = detect_llama_server(chat_port=chat_port,
                                embed_port=embed_port, timeout=timeout,
                                finder=finder, build_fn=build_fn,
                                pid_dir=pid_dir)
    chat = _llama_service("chat", llama["chat"], llama["binary"])
    embed = _llama_service("embed", llama["embed"], llama["binary"])
    ollama = ollama_status(port=ollama_port, timeout=timeout,
                           which=which, env=env)
    ready = bool(chat["healthy"] and embed["healthy"])
    fixes = [svc["fix"] for svc in (chat, embed) if svc["fix"]]
    return {"ready": ready, "chat": chat, "embed": embed,
            "ollama": ollama, "llama_state": llama["state"],
            "llama_binary": llama["binary"],
            "llama_build": llama["build"],
            "required": ["chat", "embed"],
            "fix": fixes[0] if fixes else None}


# ---------------------------------------------------------------------------
# Authorized local startup
# ---------------------------------------------------------------------------

def autostart_authorized(env=None):
    """Operator setting: CETI_AUTOSTART_LOCAL=1 authorizes the
    console to start local inference servers on its own."""
    env = os.environ if env is None else env
    return env.get("CETI_AUTOSTART_LOCAL") == "1"


def _resolve_model_path(value, role):
    """Configured GGUF path for a role, or (None, reason)."""
    if value:
        if os.path.isfile(value):
            return value, None
        cand = os.path.join(_config.models_dir(), value)
        if os.path.isfile(cand):
            return cand, None
        return None, "configured %s model not found: %s" % (role, value)
    entry = None
    if role == "chat":
        entry = _config.effective_chat_model()
    else:
        entry = _config.default_model(role)
    if not entry or not entry.get("file"):
        return None, "no %s model configured in the catalog" % role
    path = os.path.join(_config.models_dir(), entry["file"])
    if not os.path.isfile(path):
        return None, "%s model file missing: %s" % (role, path)
    return path, None


def ensure_local_inference(authorized=False, chat_model=None,
                           embed_model=None, gpu=None, ctx=32768,
                           timeout=2.0, ensure_fn=None, health_fn=None,
                           chat_port=None, embed_port=None,
                           ollama_port=11434, finder=None,
                           build_fn=None, pid_dir=None):
    """Start local chat+embed inference when (and only when)
    authorized by the operator.

    Unauthorized: starts nothing, returns the current real health
    plus how to enable autostart. Authorized: health-checks first
    (no double-start), calls hub.servers.ensure_servers with the
    configured models, then re-probes and reports the real health.
    """
    def health():
        if health_fn is not None:
            return health_fn()
        return service_health(chat_port=chat_port,
                              embed_port=embed_port,
                              ollama_port=ollama_port, timeout=timeout,
                              finder=finder, build_fn=build_fn,
                              pid_dir=pid_dir)

    current = health()
    base = {"authorized": bool(authorized), "started": False,
            "already_running": bool(current["ready"]),
            "ready": bool(current["ready"]),
            "chat_ok": bool(current["chat"]["healthy"]),
            "embed_ok": bool(current["embed"]["healthy"]),
            "health": current}
    if not authorized:
        base["state"] = "running" if current["ready"] else "disabled"
        base["detail"] = (
            "local inference autostart is off; nothing was started"
            if not current["ready"] else
            "local inference already running; autostart is off")
        base["fix"] = ("enable the operator autostart setting "
                       "(CETI_AUTOSTART_LOCAL=1) or start the servers "
                       "from the Servers card")
        return base
    if current["ready"]:
        base["state"] = "running"
        base["detail"] = "chat and embed servers already healthy"
        base["fix"] = None
        return base
    if ctx not in (16384, 32768):
        base["state"] = "error"
        base["detail"] = "ctx must be 16384 or 32768"
        base["fix"] = "retry with ctx=16384 or ctx=32768"
        return base
    chat_path, chat_err = _resolve_model_path(chat_model, "chat")
    embed_path, embed_err = _resolve_model_path(embed_model, "embed")
    problems = [e for e in (chat_err, embed_err) if e]
    if problems:
        base["state"] = "error"
        base["detail"] = "; ".join(problems)
        base["fix"] = ("download/select the configured GGUF models, "
                       "then retry")
        return base
    if gpu is None:
        try:
            from ..llama import gpu_info as _gpu_info
            gpu = _gpu_info().startswith("NVIDIA")
        except Exception:
            gpu = False
    if ensure_fn is None:
        from ..servers import ensure_servers as ensure_fn
    try:
        ensure_fn(chat_path, embed_path, bool(gpu), ctx)
    except Exception as e:
        after = health()
        base.update({"state": "error", "ready": bool(after["ready"]),
                     "chat_ok": bool(after["chat"]["healthy"]),
                     "embed_ok": bool(after["embed"]["healthy"]),
                     "health": after,
                     "detail": "server start failed: %s" % type(e).__name__,
                     "fix": after.get("fix")})
        return base
    after = health()
    base.update({"started": True,
                 "state": "running" if after["ready"] else "not_ready",
                 "ready": bool(after["ready"]),
                 "chat_ok": bool(after["chat"]["healthy"]),
                 "embed_ok": bool(after["embed"]["healthy"]),
                 "health": after,
                 "detail": ("local inference started" if after["ready"]
                            else "start attempted; not all required "
                                 "services are healthy yet"),
                 "fix": after.get("fix")})
    return base


# ---------------------------------------------------------------------------
# Endpoint capability probe
# ---------------------------------------------------------------------------

def _split_base(base):
    """(v1_base, root_base) for an OpenAI-compatible base URL."""
    from .router import validate_base
    clean = validate_base(base)
    if clean.endswith("/v1"):
        return clean, clean[:-3]
    return clean + "/v1", clean


def _context_from_models_entry(entry):
    if not isinstance(entry, dict):
        return None
    for key in ("context_length", "context", "max_context_length",
                "context_limit", "n_ctx"):
        value = entry.get(key)
        if isinstance(value, int) and not isinstance(value, bool) \
                and value > 0:
            return value
    return None


_TEXT_TOOL_PATTERNS = (
    re.compile(r"<tool_call", re.I),
    re.compile(r"<function\s*=\s*" + _TOOL_NAME, re.I),
    re.compile(r'"name"\s*:\s*"' + _TOOL_NAME + r'"'),
    re.compile(r"\b" + _TOOL_NAME + r"\s*\("),
    re.compile(r'"tool_calls"\s*:'),
)


def _looks_like_text_tool_call(content):
    if not content or not isinstance(content, str):
        return False
    return any(p.search(content) for p in _TEXT_TOOL_PATTERNS)


def _structured_args_ok(tool_calls):
    for tc in tool_calls or []:
        fn = (tc or {}).get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, dict):
            return True
        if isinstance(args, str):
            try:
                return isinstance(json.loads(args), dict)
            except Exception:
                continue
    return False


def _model_matches(requested, listed_id):
    """Model-id match tolerant of llama.cpp listing the full GGUF
    path as the id while profiles carry the basename (or "local")."""
    requested = str(requested or "")
    listed_id = str(listed_id or "")
    if requested == listed_id:
        return True
    req_base = os.path.basename(requested.replace("\\", "/"))
    listed_base = os.path.basename(listed_id.replace("\\", "/"))
    return bool(req_base) and req_base == listed_base


def _capability_result(**kw):
    out = {"tool_calling": "unknown", "context_limit": None,
           "structured_output": "unknown", "latency_s": None,
           "error": None, "error_kind": None,
           "model_listed": None, "available_models": []}
    out.update(kw)
    return out


def model_capabilities(base, model, key_env="", timeout=15.0,
                       probe_tools=True, max_tokens=256):
    """Probe one OpenAI-compatible endpoint's real capabilities.

    Cheap by design: GET /v1/models, GET /props (llama, best
    effort), and one tiny chat completion carrying a dummy tool.
    The 256-token budget is deliberate: reasoning models spend
    tokens thinking before the tool call, and a 64-token probe
    truncates their arguments mid-JSON (observed live on
    Qwen3.5-0.8B), which would misreport structured output.
    Returns {"tool_calling": "verified"|"text"|"unsupported"|
    "unknown", "context_limit", "structured_output":
    "verified"|"unknown", "latency_s", "error", "error_kind":
    "auth"|"unreachable"|"model_missing"|"timeout"|"http"|None,
    "model_listed", "available_models"}.

    - "verified": structured tool_calls came back (structured_output
      is "verified" too when the arguments parse as a JSON object).
    - "text": the model emitted the tool call as plain text.
    - "unsupported": the endpoint answered but produced no tool call,
      or explicitly rejected the tools parameter.
    - model_missing is only concluded when /v1/models answered and
      the chat probe 404s (servers that accept model aliases, like
      llama.cpp's "local", are not falsely flagged).
    The API key (env var named by key_env) is never returned.
    """
    key = _api_key(key_env)
    if key_env and not key:
        return _capability_result(
            error="key environment variable %s is not set" % key_env,
            error_kind="auth")
    if not model:
        return _capability_result(error="no model configured",
                                  error_kind="model_missing")
    try:
        v1_base, root_base = _split_base(base)
    except ValueError as e:
        return _capability_result(error="invalid base: %s" % e,
                                  error_kind="http")

    models = _http_json("GET", v1_base + "/models", timeout, key=key)
    available = []
    context_limit = None
    model_listed = None
    if models["status"] == 200 and isinstance(models["data"], dict):
        entries = models["data"].get("data") or []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("id"):
                available.append(str(entry["id"]))
                if _model_matches(model, str(entry["id"])):
                    context_limit = _context_from_models_entry(entry)
        available = available[:100]
        model_listed = any(_model_matches(model, listed)
                           for listed in available)
    elif models["status"] in (401, 403):
        return _capability_result(
            latency_s=models["latency_s"],
            error=models["error"], error_kind="auth")
    elif models["status"] is None:
        return _capability_result(
            latency_s=models["latency_s"],
            error=models["error"], error_kind=models["error_kind"])

    # llama.cpp /props (best effort; absent on cloud endpoints).
    props = _http_json("GET", root_base + "/props", timeout, key=key)
    if props["status"] == 200:
        _model, n_ctx = _props_fields(props["data"])
        if n_ctx:
            context_limit = n_ctx

    if not probe_tools:
        return _capability_result(
            context_limit=context_limit, latency_s=models["latency_s"],
            model_listed=model_listed, available_models=available)

    payload = {
        "model": model,
        "messages": [{"role": "user", "content":
                      "Call the %s tool with value \"ok\". "
                      "Do not answer in text." % _TOOL_NAME}],
        "tools": [{"type": "function", "function": {
            "name": _TOOL_NAME,
            "description": "Capability probe ping.",
            "parameters": {"type": "object",
                           "properties": {"value": {"type": "string"}},
                           "required": ["value"]}}}],
        "tool_choice": "auto",
        "max_tokens": int(max_tokens),
        "temperature": 0,
    }
    chat = _http_json("POST", v1_base + "/chat/completions", timeout,
                      key=key, payload=payload)
    latency = chat["latency_s"]
    if chat["status"] is None:
        return _capability_result(
            context_limit=context_limit, latency_s=latency,
            error=chat["error"], error_kind=chat["error_kind"],
            model_listed=model_listed, available_models=available)
    if chat["status"] in (401, 403):
        return _capability_result(
            context_limit=context_limit, latency_s=latency,
            error=chat["error"], error_kind="auth",
            model_listed=model_listed, available_models=available)
    if chat["status"] == 404:
        kind = "model_missing" if models["status"] == 200 else "http"
        return _capability_result(
            context_limit=context_limit, latency_s=latency,
            error=chat["error"], error_kind=kind,
            model_listed=model_listed, available_models=available)
    if chat["status"] in (400, 422):
        detail = (chat["error"] or "").lower()
        if "tool" in detail:
            return _capability_result(
                tool_calling="unsupported",
                context_limit=context_limit, latency_s=latency,
                error="endpoint rejected the tools parameter: %s"
                      % chat["error"],
                error_kind=None,
                model_listed=model_listed, available_models=available)
        return _capability_result(
            context_limit=context_limit, latency_s=latency,
            error=chat["error"], error_kind="http",
            model_listed=model_listed, available_models=available)
    if chat["status"] != 200 or not isinstance(chat["data"], dict):
        return _capability_result(
            context_limit=context_limit, latency_s=latency,
            error=chat["error"] or "unexpected response",
            error_kind="http",
            model_listed=model_listed, available_models=available)
    try:
        message = chat["data"]["choices"][0]["message"] or {}
    except Exception:
        return _capability_result(
            context_limit=context_limit, latency_s=latency,
            error="malformed chat response", error_kind="http",
            model_listed=model_listed, available_models=available)
    tool_calls = message.get("tool_calls") or []
    if tool_calls:
        return _capability_result(
            tool_calling="verified",
            structured_output=("verified"
                               if _structured_args_ok(tool_calls)
                               else "unknown"),
            context_limit=context_limit, latency_s=latency,
            model_listed=model_listed, available_models=available)
    if _looks_like_text_tool_call(message.get("content")):
        return _capability_result(
            tool_calling="text", context_limit=context_limit,
            latency_s=latency, model_listed=model_listed,
            available_models=available)
    return _capability_result(
        tool_calling="unsupported", context_limit=context_limit,
        latency_s=latency, model_listed=model_listed,
        available_models=available)


# ---------------------------------------------------------------------------
# Streaming metrics
# ---------------------------------------------------------------------------

def _normalize_usage(raw):
    raw = raw or {}
    usage = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = raw.get(name)
        usage[name] = value if isinstance(value, int) \
            and not isinstance(value, bool) else None
    if usage["total_tokens"] is None and \
            isinstance(usage["prompt_tokens"], int) and \
            isinstance(usage["completion_tokens"], int):
        usage["total_tokens"] = usage["prompt_tokens"] \
            + usage["completion_tokens"]
    return usage


def _numeric_timings(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    for key, value in raw.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[str(key)] = value
    return out or None


def stream_metrics(base, model, messages, key_env="", timeout=120.0,
                   max_tokens=512, temperature=0.2, tools=None):
    """Stream one chat completion and measure real timings.

    Returns {"ok", "content", "reasoning", "ttft_s", "prompt_s",
    "prompt_tok_s", "decode_tok_s", "decode_source"
    ("timings"|"computed"|None), "total_s", "usage", "chunks",
    "finish_reason", "timings", "error", "error_kind"}.
    "reasoning" collects reasoning_content deltas separately so a
    reasoning model that spends its budget thinking is visible
    instead of looking like an empty answer. ttft_s is measured
    from request start
    to the first token-bearing SSE chunk; prompt_s / decode_tok_s
    come from llama.cpp ``timings`` when the server sends them,
    else decode_tok_s is computed from usage + measured decode
    window, else None (never guessed from chunk counts).
    """
    key = _api_key(key_env)
    result = {"ok": False, "content": "", "reasoning": "",
              "ttft_s": None,
              "prompt_s": None, "prompt_tok_s": None,
              "decode_tok_s": None, "decode_source": None,
              "total_s": None,
              "usage": _normalize_usage(None), "chunks": 0,
              "finish_reason": None, "timings": None,
              "error": None, "error_kind": None}
    if key_env and not key:
        result.update(error="key environment variable %s is not set"
                            % key_env, error_kind="auth")
        return result
    try:
        v1_base, _root = _split_base(base)
    except ValueError as e:
        result.update(error="invalid base: %s" % e, error_kind="http")
        return result
    payload = {"model": model, "messages": messages or [],
               "stream": True,
               "stream_options": {"include_usage": True},
               "max_tokens": int(max_tokens),
               "temperature": temperature}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    headers = {"Content-Type": "application/json",
               "Accept": "text/event-stream"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(
        v1_base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"), headers=headers)
    started = time.perf_counter()
    first_token_at = None
    last_token_at = None
    content_parts = []
    content_len = 0
    reasoning_parts = []
    reasoning_len = 0
    try:
        resp = _opener_for(v1_base).open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        result.update(error="HTTP %s" % e.code,
                      error_kind=_http_error_kind(e.code),
                      total_s=round(time.perf_counter() - started, 4))
        return result
    except Exception as e:
        kind, message = _classify_exception(e)
        result.update(error=message, error_kind=kind,
                      total_s=round(time.perf_counter() - started, 4))
        return result
    try:
        while True:
            line = resp.readline()
            if not line:
                break
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            obj = _parse_json(data)
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("usage"), dict):
                result["usage"] = _normalize_usage(obj["usage"])
            timings = _numeric_timings(obj.get("timings"))
            if timings:
                result["timings"] = timings
            choices = obj.get("choices") or []
            if not choices:
                continue
            choice = choices[0] or {}
            if choice.get("finish_reason"):
                result["finish_reason"] = choice["finish_reason"]
            delta = choice.get("delta") or {}
            text = delta.get("content") or choice.get("text") or ""
            reasoning = delta.get("reasoning_content") or ""
            has_token = bool(text or reasoning or delta.get("tool_calls"))
            if has_token:
                now = time.perf_counter()
                if first_token_at is None:
                    first_token_at = now
                last_token_at = now
                result["chunks"] += 1
            if text and content_len < 200_000:
                content_parts.append(text)
                content_len += len(text)
            if reasoning and reasoning_len < 200_000:
                reasoning_parts.append(reasoning)
                reasoning_len += len(reasoning)
    except Exception as e:
        kind, message = _classify_exception(e)
        result.update(error=message, error_kind=kind)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    ended = time.perf_counter()
    result["total_s"] = round(ended - started, 4)
    result["content"] = "".join(content_parts)
    result["reasoning"] = "".join(reasoning_parts)
    if first_token_at is not None:
        result["ttft_s"] = round(first_token_at - started, 4)
    timings = result["timings"] or {}
    if isinstance(timings.get("prompt_ms"), (int, float)):
        result["prompt_s"] = round(timings["prompt_ms"] / 1000.0, 4)
    if isinstance(timings.get("prompt_per_second"), (int, float)):
        result["prompt_tok_s"] = round(timings["prompt_per_second"], 2)
    if isinstance(timings.get("predicted_per_second"), (int, float)):
        result["decode_tok_s"] = round(
            timings["predicted_per_second"], 2)
        result["decode_source"] = "timings"
    else:
        completion = result["usage"].get("completion_tokens")
        if isinstance(completion, int) and completion > 0 \
                and first_token_at is not None \
                and last_token_at is not None \
                and last_token_at > first_token_at:
            result["decode_tok_s"] = round(
                completion / (last_token_at - first_token_at), 2)
            result["decode_source"] = "computed"
    result["ok"] = result["error"] is None and first_token_at is not None
    if not result["ok"] and result["error"] is None:
        result["error"] = "stream ended without any token"
        result["error_kind"] = "http"
    return result


# ---------------------------------------------------------------------------
# Process / system memory
# ---------------------------------------------------------------------------

def _rss_mb():
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return round(int(parts[1]) / 1024.0, 1)
    except OSError:
        pass
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KiB, macOS reports bytes.
        divisor = 1024.0 if os.name != "nt" and rss < 10_000_000 else 1048576.0
        return round(rss / divisor, 1)
    except Exception:
        return None


def runtime_memory():
    """This process's RSS + system RAM, from /proc where available.
    Unmeasurable values are None, never estimated."""
    total, free, available = _meminfo()
    rss = _rss_mb()
    return {"pid": os.getpid(), "rss_mb": rss,
            "ram_total_mb": total,
            "ram_free_mb": available if available is not None else free,
            "ram_available_mb": available,
            "reason": None if rss is not None else
            "process RSS could not be measured on this platform"}
