"""Provider/model selection (local-first) and the provider callable.

Operator profiles only: base URLs and key *environment variable
names* come from operator config/env. The agent can never supply a
base URL or a key. Credentials are read from the environment at
call time, sent only to the profile's own endpoint, never logged
or returned, and credentialed requests never follow redirects.

Selection is local-first: the local llama endpoint (the operator's
GPU) is preferred; escalation to an external provider happens only
on repeated failure or declared complexity, only when the profile
and job allow it, and the routing reason is recorded per call.

Privacy gate: an external provider receives no private local
file/tool data unless the profile allows private data *and* the
job disclosure policy permits it; otherwise the call is blocked
with a clear event instead of silently leaking context.
"""
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from . import policy as _policy


class PrivacyBlocked(Exception):
    """External provider would receive private local data."""


class ProviderError(Exception):
    pass


def validate_base(base):
    parsed = urllib.parse.urlsplit(str(base or ""))
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("provider base must not carry credentials/query")
    if parsed.scheme == "https":
        return str(base).rstrip("/")
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
        return str(base).rstrip("/")
    raise ValueError("Use HTTPS or a local loopback HTTP endpoint")


class ProviderProfile:
    def __init__(self, name, base, model, key_env="", kind="openai_compat",
                 external=False, allow_private_data=False,
                 allow_escalation_target=True, context_limit=None,
                 price_prompt_per_1k=None, price_completion_per_1k=None,
                 priority=100):
        self.name = name
        self.base = validate_base(base)
        self.model = model
        self.key_env = key_env or ""
        self.kind = kind
        self.external = bool(external)
        self.allow_private_data = bool(allow_private_data)
        self.allow_escalation_target = bool(allow_escalation_target)
        self.context_limit = context_limit
        self.price_prompt_per_1k = price_prompt_per_1k
        self.price_completion_per_1k = price_completion_per_1k
        self.priority = int(priority)

    def api_key(self):
        if not self.key_env:
            return ""
        return os.environ.get(self.key_env, "")

    def available(self):
        if self.key_env and not self.api_key():
            return False
        return True

    def cost_for(self, usage):
        if self.price_prompt_per_1k is None and self.price_completion_per_1k is None:
            return None
        prompt = (usage or {}).get("prompt_tokens")
        completion = (usage or {}).get("completion_tokens")
        if not isinstance(prompt, int) and not isinstance(completion, int):
            return None
        cost = 0.0
        if isinstance(prompt, int) and self.price_prompt_per_1k is not None:
            cost += prompt / 1000.0 * self.price_prompt_per_1k
        if isinstance(completion, int) and self.price_completion_per_1k is not None:
            cost += completion / 1000.0 * self.price_completion_per_1k
        return round(cost, 8)

    def to_dict(self):
        # Deliberately no key material — only the env var name.
        return {"name": self.name, "base": self.base, "model": self.model,
                "key_env": self.key_env, "kind": self.kind,
                "external": self.external,
                "allow_private_data": self.allow_private_data,
                "context_limit": self.context_limit,
                "priority": self.priority}


def default_profiles(env=None):
    """Operator profiles from environment/config. Local first."""
    env = os.environ if env is None else env
    profiles = []
    try:
        from ..config import chat_port
        local_port = chat_port()
    except Exception:
        local_port = 8080
    local_base = env.get("CETI_LOCAL_BASE") or "http://127.0.0.1:%d/v1" % local_port
    profiles.append(ProviderProfile(
        "local", local_base, env.get("CETI_LOCAL_MODEL") or "local",
        key_env="", kind="local_llama", external=False,
        allow_private_data=True, priority=0,
        context_limit=int(env["CETI_LOCAL_CONTEXT"]) if env.get("CETI_LOCAL_CONTEXT", "").isdigit() else None))
    # Existing cloud providers (hub.cloud data) when their key is set.
    try:
        from ..cloud import PROVIDERS
        cloud = PROVIDERS
    except Exception:
        cloud = {}
    order = {"openrouter": 10, "orcarouter": 20, "nvidia": 30}
    for name, info in cloud.items():
        key_env = info.get("env", "")
        if key_env and env.get(key_env):
            model = env.get("CETI_%s_MODEL" % name.upper()) or (info.get("suggest") or [""])[0]
            profiles.append(ProviderProfile(
                name, info["base"], model, key_env=key_env,
                kind="cloud", external=True,
                allow_private_data=env.get("CETI_ALLOW_PRIVATE_EXTERNAL") == "1",
                priority=order.get(name, 50)))
    # AMD / custom OpenAI-compatible profiles from operator config.
    if env.get("CETI_AMD_BASE"):
        profiles.append(ProviderProfile(
            "amd", env["CETI_AMD_BASE"], env.get("CETI_AMD_MODEL") or "",
            key_env=env.get("CETI_AMD_KEY_ENV") or "AMD_API_KEY",
            kind="openai_compat", external=True,
            allow_private_data=env.get("CETI_ALLOW_PRIVATE_EXTERNAL") == "1",
            priority=40))
    if env.get("CETI_CUSTOM_BASE"):
        profiles.append(ProviderProfile(
            "custom", env["CETI_CUSTOM_BASE"], env.get("CETI_CUSTOM_MODEL") or "",
            key_env=env.get("CETI_CUSTOM_KEY_ENV") or "",
            kind="openai_compat",
            external=env.get("CETI_CUSTOM_EXTERNAL") == "1",
            allow_private_data=env.get("CETI_ALLOW_PRIVATE_EXTERNAL") == "1",
            priority=60))
    profiles.sort(key=lambda p: p.priority)
    return profiles


def profiles_from_config(config):
    """Build profiles from an operator config dict (never agent data)."""
    profiles = []
    for entry in (config or {}).get("providers") or []:
        profiles.append(ProviderProfile(
            entry["name"], entry["base"], entry.get("model") or "",
            key_env=entry.get("key_env") or "",
            kind=entry.get("kind") or "openai_compat",
            external=bool(entry.get("external")),
            allow_private_data=bool(entry.get("allow_private_data")),
            allow_escalation_target=bool(entry.get("allow_escalation_target", True)),
            context_limit=entry.get("context_limit"),
            price_prompt_per_1k=entry.get("price_prompt_per_1k"),
            price_completion_per_1k=entry.get("price_completion_per_1k"),
            priority=entry.get("priority", 100)))
    profiles.sort(key=lambda p: p.priority)
    return profiles


def gpu_info():
    """Best-effort GPU/VRAM snapshot via nvidia-smi; None if absent."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        r = subprocess.run(
            [exe, "--query-gpu=name,memory.total,memory.used,driver_version",
             "--format=csv,noheader"], shell=False, capture_output=True,
            text=True, errors="replace", timeout=15)
        if r.returncode != 0:
            return None
        return {"nvidia_smi": (r.stdout or "").strip()[:500]}
    except Exception:
        return None


def _normalize_usage(raw):
    raw = raw or {}
    usage = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = raw.get(key)
        usage[key] = int(value) if isinstance(value, int) and not isinstance(value, bool) else None
    if usage["total_tokens"] is None and isinstance(usage["prompt_tokens"], int) \
            and isinstance(usage["completion_tokens"], int):
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage


def _normalize_message(message):
    message = message or {}
    calls = []
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args or {})
        calls.append({"id": tc.get("id") or "", "type": "function",
                      "function": {"name": fn.get("name") or "",
                                   "arguments": args}})
    out = {"role": "assistant", "content": message.get("content")}
    if calls:
        out["tool_calls"] = calls
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def http_transport(profile, payload, timeout=180):
    """OpenAI-compatible POST. No redirects; key from env only."""
    key = profile.api_key()
    if profile.key_env and not key:
        raise ProviderError("configured API key environment variable is missing")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(
        profile.base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"), headers=headers)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read(8_000_000))
    except urllib.error.HTTPError as e:
        raise ProviderError("provider HTTP %s" % e.code) from None
    except Exception as e:
        raise ProviderError("provider request failed: %s" % type(e).__name__) from None


def contains_private_data(request):
    """Heuristic + explicit flag: tool results and file excerpts are
    private local data."""
    if request.get("has_private_data"):
        return True
    for msg in request.get("messages") or []:
        if msg.get("role") == "tool":
            return True
        content = msg.get("content") or ""
        if isinstance(content, str) and ("[private-file:" in content or
                                         "[retrieved-excerpt:" in content):
            return True
    return False


class Router:
    """Local-first selection with recorded routing reasons."""

    def __init__(self, profiles=None, transport=None, store=None):
        self.profiles = list(profiles) if profiles is not None else default_profiles()
        self.transport = transport or http_transport
        self.store = store

    def select(self, request):
        failures = int(request.get("failures") or 0)
        complexity = str(request.get("complexity") or "normal")
        allow_escalation = bool(request.get("allow_escalation"))
        preferred = request.get("preferred_provider") or ""
        available = [p for p in self.profiles if p.available()]
        if not available:
            raise ProviderError("no provider profile is available")
        local = next((p for p in available if not p.external), None)
        if preferred:
            match = next((p for p in available if p.name == preferred), None)
            if match is not None:
                return match, "operator-preferred provider %s" % preferred
        escalate = allow_escalation and (failures >= 2 or complexity == "high")
        if local is not None and not escalate:
            return local, "local-first: local provider available (RTX/local llama preferred)"
        if escalate:
            external = next((p for p in available
                             if p.external and p.allow_escalation_target), None)
            if external is not None:
                reason = ("escalated to %s: failures=%d complexity=%s, "
                          "escalation authorized" % (external.name, failures, complexity))
                return external, reason
            if local is not None:
                return local, "escalation requested but no external profile available; staying local"
        first = available[0]
        return first, "selected highest-priority available provider %s" % first.name

    def complete(self, request):
        """request -> {message, usage, provider, model, latency_s,
        cost, tokens_per_sec, context_utilization, routing_reason,
        gpu, raw?}. Raises PrivacyBlocked / ProviderError."""
        profile, reason = self.select(request)
        disclosure = str(request.get("disclosure_policy") or "local_only")
        if profile.external and contains_private_data(request):
            permitted = profile.allow_private_data and disclosure in (
                "allow_private_external", "external_ok")
            if not permitted:
                if self.store is not None and request.get("job_id"):
                    self.store.add_event(
                        request["job_id"], "privacy_blocked",
                        "external provider %s blocked from private local data" % profile.name,
                        data={"provider": profile.name, "reason": reason})
                raise PrivacyBlocked(
                    "external provider %s would receive private local data; "
                    "profile/disclosure policy does not permit it" % profile.name)
        payload = {"model": profile.model,
                   "messages": request.get("messages") or [],
                   "max_tokens": int(request.get("max_tokens") or 1024),
                   "temperature": request.get("temperature", 0.2)}
        if request.get("tools"):
            payload["tools"] = request["tools"]
            payload["tool_choice"] = "auto"
        started = time.time()
        raw = self.transport(profile, payload)
        latency = time.time() - started
        try:
            message = raw["choices"][0]["message"]
        except Exception:
            raise ProviderError("provider returned a malformed response") from None
        usage = _normalize_usage(raw.get("usage"))
        completion = usage.get("completion_tokens")
        tps = (completion / latency) if (isinstance(completion, int) and latency > 0) else None
        context_est = request.get("context_tokens_est")
        utilization = None
        if profile.context_limit and isinstance(context_est, int):
            utilization = round(context_est / float(profile.context_limit), 4)
        return {"message": _normalize_message(message), "usage": usage,
                "provider": profile.name, "model": profile.model,
                "latency_s": round(latency, 4),
                "cost": profile.cost_for(usage),
                "tokens_per_sec": round(tps, 2) if tps else None,
                "context_utilization": utilization,
                "routing_reason": reason,
                "gpu": gpu_info() if not profile.external else None}


def legacy_complete(job, transport=None):
    """Kit-preview compatible complete(job) -> (message, usage).

    The job dict carries the operator-chosen base/model/key_env
    (from ``autonomy.create``); the endpoint is validated exactly
    like the preview: HTTPS or loopback HTTP, no credentials in
    the URL, no redirects.
    """
    base = validate_base(job.get("base") or "")
    key_env = job.get("key_env") or ""
    key = os.environ.get(key_env, "") if key_env else ""
    if key_env and not key:
        raise ValueError("Configured API key environment variable is missing")
    profile = ProviderProfile("legacy", base, job.get("model") or "",
                              key_env=key_env, kind="openai_compat",
                              external=not base.startswith("http://"))
    payload = {"model": job.get("model"), "messages": job.get("messages"),
               "tools": job.get("tools"), "tool_choice": "auto",
               "max_tokens": job.get("max_output")}
    if transport is not None:
        raw = transport(profile, payload)
    else:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"), headers=headers)
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(req, timeout=120) as r:
            raw = json.loads(r.read(4_000_000))
    usage = {}
    for key_name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = (raw.get("usage") or {}).get(key_name)
        if isinstance(value, int):
            usage[key_name] = value
    return raw["choices"][0]["message"], usage
