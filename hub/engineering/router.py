"""Provider/model selection (local-first) and the provider callable.

Operator profiles only: base URLs and key *environment variable
names* come from operator config/env. The agent can never supply a
base URL or a key. Credentials are read from the environment at
call time, sent only to the profile's own endpoint, never logged
or returned, and credentialed requests never follow redirects.

Selection is local-first with adaptive roles (Phase A.1):

- WORKER profiles (small local models) handle routine work.
- REASONER profiles (stronger local or cloud models) take over
  when escalation signals trip: repeated tool-call parse
  failures, loop detection, repeated compile/test failures, a
  missing capability, or context overflow. Escalation to a
  *local* reasoner needs no cloud permission; escalation to a
  cloud reasoner requires ``allow_escalation`` on the request
  (operator privacy + budget permission) and still passes the
  privacy gate below.
- VERIFIER is not a model role that can pass work: deterministic
  verification lives in ``verifier.py``. A ``review`` request kind
  may ask a reasoner-profile model for an advisory review; its
  output is a claim supplement, never a substitute for the
  deterministic checks.

Every selection records the routing reason, the effective role,
and ``switched_from`` when the provider changed mid-mission, so a
model switch is visible in usage rows and events. Persona,
memory, and task state live in the store/context layer, never in
provider state, so switching models preserves identity.

Privacy gate: an external provider receives no private local
file/tool data unless the profile allows private data *and* the
job disclosure policy permits it; otherwise the call is blocked
with a clear event instead of silently leaking context. Cloud
escalation only ever sends what the existing context machinery
built (targeted excerpts); routing never widens the payload.

Transport: streaming (SSE) is attempted first so time-to-first-
token, prompt processing, and decode rates are measured from the
wire; a stream failure falls back to the non-streaming POST and
records the fallback. Models that emit tool calls as *content*
(e.g. Qwen2.5-Coder via llama.cpp) are handled by a content
parser fallback when no structured ``tool_calls`` are present.
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import assisted as _assisted
from . import policy as _policy

ROLES = ("worker", "reasoner", "any")
MAX_TOOL_CALLS_PER_TURN = 8

# Escalation signal thresholds (worker -> reasoner).
ESCALATION_THRESHOLDS = {
    "tool_parse_failures": 2,
    "compile_failures": 2,
}


class PrivacyBlocked(Exception):
    """External provider would receive private local data."""


class ProviderError(Exception):
    """Provider call failure. ``status`` carries the HTTP status
    when the failure came from an HTTP response; configuration
    statuses (400/401/403/404) will not heal on retry."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def escalation_triggered(signals):
    """(triggered, reason) for an escalation_signals dict.

    Signals: tool_parse_failures (int), loop_detected (bool),
    compile_failures (int), capability_missing (bool),
    context_overflow (bool). Missing keys count as untripped.
    """
    signals = signals or {}
    reasons = []
    if int(signals.get("tool_parse_failures") or 0) >= \
            ESCALATION_THRESHOLDS["tool_parse_failures"]:
        reasons.append("tool_parse_failures=%d" %
                       int(signals.get("tool_parse_failures") or 0))
    if signals.get("loop_detected"):
        reasons.append("loop_detected")
    if int(signals.get("compile_failures") or 0) >= \
            ESCALATION_THRESHOLDS["compile_failures"]:
        reasons.append("compile_failures=%d" %
                       int(signals.get("compile_failures") or 0))
    if signals.get("capability_missing"):
        reasons.append("capability_missing")
    if signals.get("context_overflow"):
        reasons.append("context_overflow")
    return bool(reasons), ", ".join(reasons)


def validate_base(base):
    parsed = urllib.parse.urlsplit(str(base or ""))
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("provider base must not carry credentials/query")
    if parsed.scheme == "https":
        return str(base).rstrip("/")
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
        return str(base).rstrip("/")
    raise ValueError("Use HTTPS or a local loopback HTTP endpoint")


def _normalize_role(role):
    role = str(role or "any").strip().lower()
    return role if role in ROLES else "any"


class ProviderProfile:
    def __init__(self, name, base, model, key_env="", kind="openai_compat",
                 external=False, allow_private_data=False,
                 allow_escalation_target=True, context_limit=None,
                 price_prompt_per_1k=None, price_completion_per_1k=None,
                 priority=100, role="any"):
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
        # worker | reasoner | any — "any" is eligible for both
        # roles; the router prefers exact role matches.
        self.role = _normalize_role(role)

    def serves_role(self, role):
        """True when this profile may serve the requested role.

        ``verifier`` (advisory model review) is served by reasoner
        or any profiles — never by a worker-only profile.
        """
        role = str(role or "worker").lower()
        if role in ("reasoner", "verifier"):
            return self.role in ("reasoner", "any")
        return self.role in ("worker", "any")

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
                "priority": self.priority, "role": self.role}


def _env_role(env, name, default):
    return _normalize_role(env.get("CETI_%s_ROLE" % name.upper()) or default)


def default_profiles(env=None):
    """Operator profiles from environment/config. Local first.

    Roles are operator-driven via ``CETI_<NAME>_ROLE``; the local
    profile defaults to worker (routine work stays on the small
    local model) and external profiles default to reasoner.
    """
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
        role=_env_role(env, "local", "worker"),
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
                role=_env_role(env, name, "reasoner"),
                priority=order.get(name, 50)))
    # AMD / custom OpenAI-compatible profiles from operator config.
    if env.get("CETI_AMD_BASE"):
        profiles.append(ProviderProfile(
            "amd", env["CETI_AMD_BASE"], env.get("CETI_AMD_MODEL") or "",
            key_env=env.get("CETI_AMD_KEY_ENV") or "AMD_API_KEY",
            kind="openai_compat", external=True,
            allow_private_data=env.get("CETI_ALLOW_PRIVATE_EXTERNAL") == "1",
            role=_env_role(env, "amd", "reasoner"),
            priority=40))
    if env.get("CETI_CUSTOM_BASE"):
        custom_external = env.get("CETI_CUSTOM_EXTERNAL") == "1"
        profiles.append(ProviderProfile(
            "custom", env["CETI_CUSTOM_BASE"], env.get("CETI_CUSTOM_MODEL") or "",
            key_env=env.get("CETI_CUSTOM_KEY_ENV") or "",
            kind="openai_compat",
            external=custom_external,
            allow_private_data=env.get("CETI_ALLOW_PRIVATE_EXTERNAL") == "1",
            role=_env_role(env, "custom",
                           "reasoner" if custom_external else "worker"),
            priority=60))
    profiles.sort(key=lambda p: p.priority)
    return profiles


def profiles_from_config(config):
    """Build profiles from an operator config dict (never agent data).

    Accepts ``role`` or the provider-store spelling ``role_hint``.
    """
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
            priority=entry.get("priority", 100),
            role=entry.get("role") or entry.get("role_hint") or "any"))
    profiles.sort(key=lambda p: p.priority)
    return profiles


def _provider_store_profiles():
    """Profiles from the operator ProviderStore, when present.

    Defensive: the provider-store module is built in parallel;
    until it lands (or if it yields nothing) the env/config
    profiles are used. Lazy import avoids a cycle with the
    compatibility shim that re-exports this module.
    """
    try:
        from . import providers as _providers
        store_cls = getattr(_providers, "ProviderStore", None)
        if store_cls is None:
            return None
        profiles = store_cls().to_router_profiles()
        profiles = [p for p in (profiles or [])
                    if isinstance(p, ProviderProfile)]
        return profiles or None
    except Exception:
        return None


_CAPABILITY_CACHE = {}


def _model_capabilities(profile):
    """Best-effort capability probe from the inference module.

    Returns {} when the module or probe is unavailable; unknown
    capabilities never block routing (the content parser and
    escalation signals cover models whose tool support is
    unverified). Results cache per (base, model) for the process
    so fresh Router instances do not re-probe per call.
    """
    cache_key = (profile.base, profile.model)
    if cache_key in _CAPABILITY_CACHE:
        return _CAPABILITY_CACHE[cache_key]
    caps = _probe_model_capabilities(profile)
    _CAPABILITY_CACHE[cache_key] = caps
    return caps


def _probe_model_capabilities(profile):
    try:
        from . import inference as _inference
        probe = getattr(_inference, "model_capabilities", None)
        if probe is None:
            return {}
        # Routing only needs the context limit; the tool-calling
        # probe spends real tokens and belongs to provider
        # management, not the per-call path.
        try:
            caps = probe(profile.base, profile.model,
                         key_env=profile.key_env, probe_tools=False)
        except TypeError:
            caps = probe(profile.base, profile.model,
                         key_env=profile.key_env)
        return caps if isinstance(caps, dict) else {}
    except Exception:
        return {}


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


def normalize_messages(messages):
    """Make a message list acceptable to strict chat templates.

    Several local-model templates (Qwen via llama.cpp --jinja)
    raise "System message must be at the beginning" when more
    than one system message is present. Leading system messages
    merge into one; a system message appearing mid-conversation
    becomes a user message carrying the same text, preserving
    position and information. Message dicts are copied, never
    mutated; tool/assistant structure is untouched.
    """
    out = []
    leading = []
    seen_non_system = False
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system" and not seen_non_system:
            leading.append(str(msg.get("content") or ""))
            continue
        if role == "system":
            out.append({"role": "user",
                        "content": "[system] "
                        + str(msg.get("content") or "")})
            continue
        seen_non_system = True
        out.append(dict(msg))
    if leading:
        out.insert(0, {"role": "system",
                       "content": "\n\n".join(
                           part for part in leading if part)})
    # Some templates (Qwen3.5 via llama.cpp --jinja) raise
    # "No user query found in messages" when the list carries
    # no user turn — reachable after compaction drops the
    # original user messages and keeps only system + tool
    # groups. Guarantee a user turn exists.
    if out and not any(m.get("role") == "user" for m in out):
        idx = 1 if out[0].get("role") == "system" else 0
        out.insert(idx, {"role": "user",
                         "content": "Continue the task."})
    return out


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


# ---- content tool-call parsing -------------------------------------
#
# Some local models (Qwen2.5-Coder via llama.cpp) emit tool calls
# as message content instead of structured tool_calls, e.g.
#   <tool-calling>{"name": "read_file", "arguments": {...}}</tool-calling>
# The parser accepts four shapes — <tool_call> tags, <tool-calling>
# tags, fenced ```json blocks, and a bare JSON object as the whole
# content — and only for tools the request actually offered, with
# object arguments. Markup that looks like a call but fails
# validation counts as a parse failure (an escalation signal).

_TAG_CALL_RE = re.compile(
    r"<tool[-_]call(?:ing)?\s*>(.*?)</tool[-_]call(?:ing)?\s*>",
    re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


def _coerce_call(obj, tool_names):
    """Validate one parsed call object -> normalized call or None."""
    if not isinstance(obj, dict):
        return None
    name = obj.get("name")
    if not isinstance(name, str) or name not in tool_names:
        return None
    args = obj.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return None
    if not isinstance(args, dict):
        return None
    return {"id": "content-" + uuid.uuid4().hex[:12], "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _looks_like_call(text):
    return '"name"' in text and '"arguments"' in text


def parse_content_tool_calls(content, tool_names,
                             max_calls=MAX_TOOL_CALLS_PER_TURN):
    """Parse tool calls out of assistant content.

    Returns (calls, cleaned_content, parse_failures). Accepted
    call markup is stripped from the cleaned content; markup that
    looked like a call but was invalid (bad JSON, unknown tool,
    non-object arguments, over the per-turn cap) increments
    parse_failures and is also stripped, so prose is never
    polluted by half-parsed calls.
    """
    tool_names = set(tool_names or [])
    if not isinstance(content, str) or not content.strip() or not tool_names:
        return [], content, 0
    calls = []
    failures = 0
    spans = []  # (start, end) of consumed markup

    def _accept(obj):
        nonlocal failures
        if len(calls) >= max_calls:
            failures += 1
            return
        call = _coerce_call(obj, tool_names)
        if call is None:
            failures += 1
        else:
            calls.append(call)

    # 1) <tool_call> / <tool-calling> tagged blocks.
    for match in _TAG_CALL_RE.finditer(content):
        spans.append(match.span())
        inner = match.group(1).strip()
        try:
            obj = json.loads(inner)
        except Exception:
            failures += 1
            continue
        if isinstance(obj, list):
            for item in obj:
                _accept(item)
        else:
            _accept(obj)

    # 2) Fenced JSON blocks (only when they claim to be calls).
    for match in _FENCE_RE.finditer(content):
        if any(s <= match.start() < e for s, e in spans):
            continue
        inner = match.group(1).strip()
        if not _looks_like_call(inner):
            continue
        spans.append(match.span())
        try:
            obj = json.loads(inner)
        except Exception:
            failures += 1
            continue
        if isinstance(obj, list):
            for item in obj:
                _accept(item)
        else:
            _accept(obj)

    # 3) Bare JSON: the whole content is one call object (or a
    # list of them). Only attempted when nothing else matched, so
    # ordinary JSON answers are untouched unless they name an
    # offered tool with object arguments.
    if not spans:
        stripped = content.strip()
        if stripped.startswith(("{", "[")) and _looks_like_call(stripped):
            # Models sometimes emit several call objects back to
            # back with no separator; decode them consecutively
            # instead of failing the whole turn.
            decoder = json.JSONDecoder()
            items = []
            pos = 0
            try:
                while pos < len(stripped):
                    while pos < len(stripped) and stripped[pos].isspace():
                        pos += 1
                    if pos >= len(stripped):
                        break
                    obj, pos = decoder.raw_decode(stripped, pos)
                    items.extend(obj if isinstance(obj, list) else [obj])
            except Exception:
                failures += 1
                return [], content, failures
            accepted_before = len(calls)
            for item in items:
                _accept(item)
            if len(calls) > accepted_before:
                return calls, "", failures
            return [], content, failures

    if not spans:
        return [], content, failures
    cleaned = []
    pos = 0
    for start, end in sorted(spans):
        cleaned.append(content[pos:start])
        pos = end
    cleaned.append(content[pos:])
    text = "".join(cleaned).strip()
    return calls, text, failures


def tool_names_from_request(request):
    names = []
    for tool in (request or {}).get("tools") or []:
        fn = (tool or {}).get("function") or {}
        name = fn.get("name") or (tool or {}).get("name")
        if name:
            names.append(str(name))
    return names


def _inject_assisted_contract(messages, tools, finish_only=False,
                              calls_only=False):
    """Append the assisted turn contract to the system message."""
    if finish_only:
        contract = _assisted.finish_contract_text()
    elif calls_only:
        contract = _assisted.calls_contract_text(tools)
    else:
        contract = _assisted.contract_text(tools)
    out = []
    injected = False
    for message in messages or []:
        message = dict(message)
        if not injected and message.get("role") == "system":
            message["content"] = "%s\n\n%s" % (
                message.get("content") or "", contract)
            injected = True
        out.append(message)
    if not injected:
        out.insert(0, {"role": "system", "content": contract})
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _request_headers(profile):
    key = profile.api_key()
    if profile.key_env and not key:
        raise ProviderError("configured API key environment variable is missing")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    return headers


def _http_error(e):
    detail = ""
    try:
        detail = e.read(2000).decode("utf-8", "replace").strip()
    except Exception:
        detail = ""
    # Provider error text (truncated) helps the runtime recognize
    # context-overflow rejections; it never carries our key.
    detail = _policy.redact_text(detail)[:300] if detail else ""
    return ProviderError("provider HTTP %s%s" % (
        e.code, (": " + detail) if detail else ""), status=e.code)


def http_transport(profile, payload, timeout=180):
    """OpenAI-compatible POST. No redirects; key from env only."""
    headers = _request_headers(profile)
    req = urllib.request.Request(
        profile.base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"), headers=headers)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read(8_000_000))
    except urllib.error.HTTPError as e:
        raise _http_error(e) from None
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError("provider request failed: %s" % type(e).__name__) from None


def http_transport_stream(profile, payload, timeout=180):
    """Streaming (SSE) OpenAI-compatible POST with wire metrics.

    Measures time-to-first-token (first content or tool-call
    delta), collects llama.cpp ``timings`` when the endpoint
    reports them (prompt_ms / prompt_per_second /
    predicted_per_second), and assembles a response in the same
    shape as :func:`http_transport` plus ``_stream_metrics``.
    Raises ProviderError on any stream failure so the caller can
    fall back to the non-streaming POST.
    """
    headers = _request_headers(profile)
    stream_payload = dict(payload)
    stream_payload["stream"] = True
    stream_payload["stream_options"] = {"include_usage": True}
    req = urllib.request.Request(
        profile.base + "/chat/completions",
        data=json.dumps(stream_payload).encode("utf-8"), headers=headers)
    opener = urllib.request.build_opener(_NoRedirect())
    started = time.time()
    ttft_s = None
    content_parts = []
    tool_deltas = {}  # index -> {id, name, arguments}
    usage = {}
    timings = {}
    saw_chunk = False
    try:
        with opener.open(req, timeout=timeout) as r:
            for raw_line in r:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except Exception:
                    continue
                saw_chunk = True
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                if isinstance(chunk.get("timings"), dict):
                    timings = chunk["timings"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    if ttft_s is None:
                        ttft_s = time.time() - started
                    content_parts.append(piece)
                for tc in delta.get("tool_calls") or []:
                    if ttft_s is None:
                        ttft_s = time.time() - started
                    idx = tc.get("index")
                    idx = idx if isinstance(idx, int) else len(tool_deltas)
                    entry = tool_deltas.setdefault(
                        idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] = fn["name"]
                    if fn.get("arguments"):
                        entry["arguments"] += fn["arguments"]
    except urllib.error.HTTPError as e:
        raise _http_error(e) from None
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError("provider stream failed: %s" %
                            type(e).__name__) from None
    if not saw_chunk:
        raise ProviderError("provider stream returned no chunks")
    latency = time.time() - started
    message = {"role": "assistant",
               "content": "".join(content_parts) or None}
    if tool_deltas:
        message["tool_calls"] = [
            {"id": tool_deltas[i]["id"] or ("stream-%d" % i),
             "type": "function",
             "function": {"name": tool_deltas[i]["name"],
                          "arguments": tool_deltas[i]["arguments"] or "{}"}}
            for i in sorted(tool_deltas)]
    metrics = {"ttft_s": round(ttft_s, 4) if ttft_s is not None else None,
               "prompt_ms": timings.get("prompt_ms"),
               "prompt_per_second": timings.get("prompt_per_second"),
               "predicted_per_second": timings.get("predicted_per_second"),
               "stream_fallback": False,
               "stream_latency_s": round(latency, 4)}
    return {"choices": [{"message": message}], "usage": usage,
            "timings": timings, "_stream_metrics": metrics}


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
    """Local-first, role-aware selection with recorded reasons."""

    def __init__(self, profiles=None, transport=None, store=None,
                 stream=True):
        if profiles is not None:
            self.profiles = list(profiles)
        else:
            self.profiles = _provider_store_profiles() or default_profiles()
        self.transport = transport or http_transport
        self._custom_transport = transport is not None
        self.store = store
        self.stream = bool(stream)
        self._capability_cache = {}

    # -- selection ----------------------------------------------------
    def context_limit_for(self, request):
        """Context limit of the profile this request would select,
        or None when unknown/unselectable. Used by the runtime to
        budget context assembly BEFORE the provider call, so the
        assembled prompt (messages + tool schemas + output
        reservation) fits the serving window instead of being
        rejected by the server."""
        try:
            detailed = self.select_detailed(request)
        except Exception:
            return None
        profile = detailed.get("profile")
        if profile is None:
            return None
        return self._context_limit(profile)

    def _context_limit(self, profile):
        if profile.context_limit:
            return profile.context_limit
        if profile.name not in self._capability_cache:
            self._capability_cache[profile.name] = _model_capabilities(profile)
        limit = self._capability_cache[profile.name].get("context_limit")
        return int(limit) if isinstance(limit, int) and limit > 0 else None

    def select_detailed(self, request):
        """Full selection record: {profile, routing_reason, role,
        switched_from, escalated, escalation_reason}."""
        request = request or {}
        failures = int(request.get("failures") or 0)
        complexity = str(request.get("complexity") or "normal")
        allow_escalation = bool(request.get("allow_escalation"))
        preferred = request.get("preferred_provider") or ""
        current = request.get("current_provider") or ""
        kind = str(request.get("kind") or "task")
        requested_role = str(request.get("role") or "").lower()
        signals = dict(request.get("escalation_signals") or {})
        available = [p for p in self.profiles if p.available()]
        if not available:
            raise ProviderError("no provider profile is available")
        available.sort(key=lambda p: p.priority)

        def _record(profile, reason, role, escalated=False, esc_reason=""):
            return {"profile": profile, "routing_reason": reason,
                    "role": role,
                    "switched_from": (current if current and
                                      current != profile.name else None),
                    "escalated": bool(escalated),
                    "escalation_reason": esc_reason}

        # Operator-forced provider wins over automatic routing
        # (the privacy gate in complete() still applies).
        if preferred:
            match = next((p for p in available if p.name == preferred), None)
            if match is not None:
                role = requested_role or (
                    "reasoner" if match.role == "reasoner" else "worker")
                if kind == "review":
                    role = "verifier"
                return _record(
                    match, "operator-preferred provider %s" % preferred, role)

        # Context overflow is also detected from the size estimate
        # against the current/worker profile's known limit.
        context_est = request.get("context_tokens_est")
        if isinstance(context_est, int) and context_est > 0:
            worker_local = next(
                (p for p in available
                 if not p.external and p.serves_role("worker")), None)
            limit = self._context_limit(worker_local) if worker_local else None
            if limit and context_est > limit:
                signals["context_overflow"] = True

        triggered, esc_reason = escalation_triggered(signals)
        legacy_trigger = failures >= 2 or complexity == "high"
        if legacy_trigger and not triggered:
            triggered = True
            esc_reason = "failures=%d complexity=%s" % (failures, complexity)
        want_reasoner = triggered or requested_role in ("reasoner", "verifier") \
            or kind == "review"
        effective_role = "verifier" if kind == "review" else (
            "reasoner" if want_reasoner else "worker")

        if want_reasoner:
            # Stronger local first: a local reasoner switch needs
            # no cloud permission and keeps data on the box.
            local_reasoner = next(
                (p for p in available
                 if not p.external and p.serves_role("reasoner")
                 and p.role == "reasoner"), None)
            if local_reasoner is not None:
                return _record(
                    local_reasoner,
                    "escalated to local reasoner %s: %s" % (
                        local_reasoner.name,
                        esc_reason or "reasoner role requested"),
                    effective_role, escalated=True, esc_reason=esc_reason)
            # A local "any" profile can reason when it is not the
            # worker that just struggled; if it is the only local
            # profile it still serves (no switch, role recorded).
            local_any = next(
                (p for p in available
                 if not p.external and p.serves_role("reasoner")), None)
            cloud_reasoner = next(
                (p for p in available
                 if p.external and p.allow_escalation_target
                 and p.serves_role("reasoner")), None)
            if cloud_reasoner is not None and allow_escalation:
                # Prefer cloud over re-asking the same local worker
                # only when escalation actually triggered (or the
                # local profile cannot serve the reasoner role).
                if triggered or local_any is None:
                    return _record(
                        cloud_reasoner,
                        "escalated to %s: %s, escalation authorized" % (
                            cloud_reasoner.name,
                            esc_reason or "reasoner role requested"),
                        effective_role, escalated=True,
                        esc_reason=esc_reason)
            if local_any is not None:
                if cloud_reasoner is not None and not allow_escalation:
                    reason = ("reasoner requested (%s) but cloud escalation "
                              "is not authorized; staying local on %s" % (
                                  esc_reason or "role", local_any.name))
                else:
                    reason = ("local reasoner role served by %s (%s)" % (
                        local_any.name, esc_reason or "role requested"))
                return _record(local_any, reason, effective_role,
                               escalated=triggered, esc_reason=esc_reason)
            if cloud_reasoner is not None:
                if allow_escalation:
                    return _record(
                        cloud_reasoner,
                        "escalated to %s: %s, escalation authorized" % (
                            cloud_reasoner.name,
                            esc_reason or "reasoner role requested"),
                        effective_role, escalated=True,
                        esc_reason=esc_reason)
                # Cloud is the only reasoner but escalation is not
                # authorized: degrade to the local worker with the
                # block recorded, rather than failing the mission.
                local_worker = next(
                    (p for p in available if not p.external), None)
                if local_worker is not None:
                    return _record(
                        local_worker,
                        "reasoner requested (%s) but cloud escalation "
                        "is not authorized; staying local on %s" % (
                            esc_reason or "role", local_worker.name),
                        effective_role, escalated=False,
                        esc_reason=esc_reason)
                raise ProviderError(
                    "reasoner role needs cloud escalation, which is "
                    "not authorized for this job")
            # No reasoner-capable profile at all: fall through to
            # the worker selection with the reason recorded.
            worker = next(
                (p for p in available if p.serves_role("worker")), None)
            if worker is not None:
                return _record(
                    worker,
                    "escalation requested (%s) but no reasoner profile "
                    "is available; staying on %s" % (esc_reason, worker.name),
                    effective_role, escalated=False, esc_reason=esc_reason)

        # Worker path: role-matching local first.
        local_worker = next(
            (p for p in available
             if not p.external and p.serves_role("worker")), None)
        if local_worker is not None:
            return _record(
                local_worker,
                "local-first: worker role on local provider %s" %
                local_worker.name, "worker")
        local = next((p for p in available if not p.external), None)
        if local is not None:
            return _record(
                local,
                "local-first: local provider available (RTX/local llama preferred)",
                "worker")
        first = available[0]
        return _record(
            first, "selected highest-priority available provider %s" % first.name,
            effective_role)

    def select(self, request):
        """Backward-compatible (profile, routing_reason) selection."""
        detailed = self.select_detailed(request)
        return detailed["profile"], detailed["routing_reason"]

    # -- completion -----------------------------------------------------
    def _call_transport(self, profile, payload, request):
        """Streaming first (default transport), honest fallback."""
        if self.stream and not self._custom_transport:
            try:
                return http_transport_stream(profile, payload)
            except ProviderError:
                raw = http_transport(profile, payload)
                if isinstance(raw, dict):
                    raw["_stream_metrics"] = {
                        "ttft_s": None, "prompt_ms": None,
                        "prompt_per_second": None,
                        "predicted_per_second": None,
                        "stream_fallback": True}
                return raw
        return self.transport(profile, payload)

    def complete(self, request):
        """request -> {message, usage, provider, model, latency_s,
        cost, tokens_per_sec, ttft_s, prompt_ms, prompt_per_second,
        context_utilization, routing_reason, role, switched_from,
        tool_call_source, tool_parse_failures, gpu}.

        Raises PrivacyBlocked / ProviderError."""
        selection = self.select_detailed(request)
        profile = selection["profile"]
        reason = selection["routing_reason"]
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
                   "messages": normalize_messages(
                       request.get("messages") or []),
                   "max_tokens": int(request.get("max_tokens") or 1024),
                   "temperature": request.get("temperature", 0.2)}
        # Assisted mode: on local (non-external) llama.cpp
        # profiles, constrain the turn to the JSON envelope via
        # a response-format grammar; the tool schemas ride in
        # the system contract instead of the tools parameter.
        # External profiles keep native tool calls (the runtime
        # repair layer still applies). A provider that rejects
        # the grammar gets one unconstrained retry, journaled
        # via the result flags.
        grammar_applied = False
        grammar_fallback = False
        if request.get("assisted_mode") \
                and request.get("response_format") \
                and not profile.external:
            payload["response_format"] = request["response_format"]
            payload["messages"] = _inject_assisted_contract(
                payload["messages"], request.get("tools") or [],
                finish_only=bool(request.get("assisted_finish_only")),
                calls_only=bool(request.get("assisted_calls_only")))
            grammar_applied = True
        elif request.get("tools"):
            payload["tools"] = request["tools"]
            payload["tool_choice"] = "auto"
        started = time.time()
        try:
            raw = self._call_transport(profile, payload, request)
        except ProviderError as exc:
            if grammar_applied and getattr(exc, "status", None) \
                    in (400, 422):
                payload = {"model": profile.model,
                           "messages": normalize_messages(
                               request.get("messages") or []),
                           "max_tokens": int(
                               request.get("max_tokens") or 1024),
                           "temperature":
                               request.get("temperature", 0.2)}
                if request.get("tools"):
                    payload["tools"] = request["tools"]
                    payload["tool_choice"] = "auto"
                raw = self._call_transport(profile, payload, request)
                grammar_applied = False
                grammar_fallback = True
            else:
                raise
        latency = time.time() - started
        try:
            message = raw["choices"][0]["message"]
        except Exception:
            raise ProviderError("provider returned a malformed response") from None
        normalized = _normalize_message(message)
        # Grammar envelope (assisted mode): the constrained turn
        # is one JSON object — calls or finish. Parse it into
        # the standard shape; if the server ignored the grammar
        # the content fallback below still applies.
        tool_call_source = "structured" if normalized.get("tool_calls") else "none"
        parse_failures = 0
        if grammar_applied and not normalized.get("tool_calls"):
            env_calls, finish_text = _assisted.parse_envelope(
                normalized.get("content"))
            if env_calls:
                normalized["tool_calls"] = env_calls
                normalized["content"] = None
                tool_call_source = "grammar"
            elif finish_text is not None:
                normalized["content"] = finish_text
                tool_call_source = "grammar"
        # Content tool-call fallback for models that emit calls as
        # text (structured tool_calls stay authoritative).
        if not normalized.get("tool_calls") and request.get("tools"):
            calls, cleaned, parse_failures = parse_content_tool_calls(
                normalized.get("content"), tool_names_from_request(request))
            if calls:
                normalized["tool_calls"] = calls
                normalized["content"] = cleaned or None
                tool_call_source = "content_parsed"
            elif parse_failures:
                normalized["content"] = cleaned or None
        usage = _normalize_usage(raw.get("usage"))
        metrics = raw.get("_stream_metrics") or {}
        timings = raw.get("timings") or {}
        prompt_ms = metrics.get("prompt_ms")
        if prompt_ms is None:
            prompt_ms = timings.get("prompt_ms")
        prompt_per_second = metrics.get("prompt_per_second")
        if prompt_per_second is None:
            prompt_per_second = timings.get("prompt_per_second")
        predicted = metrics.get("predicted_per_second")
        if predicted is None:
            predicted = timings.get("predicted_per_second")
        completion = usage.get("completion_tokens")
        if isinstance(predicted, (int, float)) and predicted > 0:
            tps = float(predicted)
        elif isinstance(completion, int) and latency > 0:
            tps = completion / latency
        else:
            tps = None
        ttft_s = metrics.get("ttft_s")
        if ttft_s is None and isinstance(prompt_ms, (int, float)):
            # Non-streaming llama responses still report prompt
            # processing time; that is the honest TTFT floor.
            ttft_s = round(prompt_ms / 1000.0, 4)
        context_est = request.get("context_tokens_est")
        utilization = None
        limit = self._context_limit(profile)
        if limit and isinstance(context_est, int):
            utilization = round(context_est / float(limit), 4)
        return {"message": normalized, "usage": usage,
                "provider": profile.name, "model": profile.model,
                "latency_s": round(latency, 4),
                "cost": profile.cost_for(usage),
                "tokens_per_sec": round(tps, 2) if tps else None,
                "ttft_s": ttft_s,
                "prompt_ms": prompt_ms,
                "prompt_per_second": prompt_per_second,
                "stream_fallback": bool(metrics.get("stream_fallback")),
                "context_utilization": utilization,
                "routing_reason": reason,
                "role": selection["role"],
                "switched_from": selection["switched_from"],
                "escalated": selection["escalated"],
                "escalation_reason": selection["escalation_reason"],
                "tool_call_source": tool_call_source,
                "tool_parse_failures": parse_failures,
                "grammar_applied": grammar_applied,
                "grammar_fallback": grammar_fallback,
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
