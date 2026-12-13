"""Operator provider manager store (Phase A.1, section 2).

The persistent registry behind the console's provider manager UI.
Records live OUTSIDE the repo in a JSON file (default
``<data_dir>/autonomy/providers.json``), written atomically with
0600 permissions. A record holds operator configuration only:
endpoint, model, the *name* of the environment variable holding
the API key (``key_env``), routing policy, prices, and the last
capability probe. Key material is never accepted, stored, logged,
or returned — ``upsert`` rejects values that look like raw keys,
and ``public_list`` exposes only ``key_env`` + ``key_configured``.

Coordinator wiring (console_bridge / web / UI) should use:

- ``ProviderStore(path=None)`` — ``list()`` / ``get(name)`` /
  ``upsert(record)`` / ``delete(name)`` / ``set_priority(name, n)``
- ``store.public_list()`` — UI-safe records (no secrets, ever)
- ``store.test(name)`` — run ``inference.model_capabilities`` and
  persist the result as ``capabilities`` + ``probed_at``
- ``store.to_router_profiles()`` — enabled records as
  ``router.ProviderProfile`` objects merged over
  ``router.default_profiles()`` (store wins on name conflict,
  including disabled records: turning a provider off in the store
  does not resurrect its env twin)
- ``store.seed_defaults()`` — create local_llama + ollama entries
  when absent, pointed at detected endpoints; never overwrites
  operator edits

Record fields: name, kind (local_llama|openrouter|nvidia|
orcarouter|amd|ollama|custom), base, model, key_env, external
(derived from the base host: non-loopback -> True), 
allow_private_data, allow_escalation_target, priority,
context_limit, price_prompt_per_1k, price_completion_per_1k,
role_hint (worker|reasoner|any), enabled, capabilities,
probed_at, created_at, updated_at.

Backward compatibility: this module previously re-exported the
router API; those names are still exported below.
"""
import copy
import json
import os
import re
import threading
import time
import urllib.parse

from .. import config as _config
from . import inference as _inference
from .router import (  # noqa: F401  (compat re-exports)
    PrivacyBlocked, ProviderError, ProviderProfile, Router,
    default_profiles, gpu_info, legacy_complete, validate_base)

__all__ = ["ProviderStore", "KINDS", "ROLE_HINTS", "validate_record",
           "default_store_path",
           # compat re-exports from router
           "Router", "ProviderProfile", "PrivacyBlocked",
           "ProviderError", "default_profiles", "gpu_info",
           "legacy_complete", "validate_base"]

KINDS = ("local_llama", "openrouter", "nvidia", "orcarouter", "amd",
         "ollama", "custom")
ROLE_HINTS = ("worker", "reasoner", "any")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_KEY_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")

# Prefixes / shapes that mark a value as a raw credential rather
# than configuration. Applied to every string in a record.
_KEY_PREFIXES = ("sk-", "sk_", "hf_", "ghp_", "gho_", "github_pat_",
                 "nvapi-", "xai-", "akia", "bearer ", "AIza")
_KEYISH_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}|hf_[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{8,}"
    r"|github_pat_[A-Za-z0-9_]{8,}|nvapi-[A-Za-z0-9_\-]{8,}"
    r"|xai-[A-Za-z0-9_\-]{8,})")

_ALLOWED_FIELDS = {
    "name", "kind", "base", "model", "key_env", "external",
    "allow_private_data", "allow_escalation_target", "priority",
    "context_limit", "price_prompt_per_1k",
    "price_completion_per_1k", "role_hint", "enabled",
    "capabilities", "probed_at",
}
_SECRET_FIELD_NAMES = {"api_key", "apikey", "key", "secret", "token",
                       "password", "authorization", "credential",
                       "credentials"}


def default_store_path():
    return os.path.join(_config.data_dir(), "autonomy",
                        "providers.json")


def _looks_like_key(value):
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    if any(low.startswith(p.lower()) for p in _KEY_PREFIXES):
        return True
    return bool(_KEYISH_RE.search(value))


def _scan_for_key_material(obj, key_env="", env=None, path="record"):
    """Raise ValueError if any string looks like a raw key, or
    contains the live value of the named env key."""
    env = os.environ if env is None else env
    live = env.get(key_env, "") if key_env else ""
    if isinstance(obj, str):
        if _looks_like_key(obj):
            raise ValueError(
                "%s looks like a raw API key; store only the "
                "environment variable NAME in key_env" % path)
        if live and live in obj:
            raise ValueError(
                "%s contains the live value of %s; keys are never "
                "stored" % (path, key_env))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _SECRET_FIELD_NAMES:
                raise ValueError(
                    "field %r must not be stored; use key_env (the "
                    "environment variable name) instead" % k)
            _scan_for_key_material(v, key_env, env, "%s.%s" % (path, k))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _scan_for_key_material(v, key_env, env,
                                   "%s[%d]" % (path, i))


def _derived_external(base):
    host = (urllib.parse.urlsplit(base).hostname or "").lower()
    return host not in ("localhost", "127.0.0.1", "::1")


def _require_bool(value, field):
    if not isinstance(value, bool):
        raise ValueError("%s must be a boolean" % field)
    return value


def _require_int(value, field, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("%s must be an integer" % field)
    if minimum is not None and value < minimum:
        raise ValueError("%s must be >= %d" % (field, minimum))
    if maximum is not None and value > maximum:
        raise ValueError("%s must be <= %d" % (field, maximum))
    return value


def _optional_price(value, field):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s must be a number or null" % field)
    if value < 0:
        raise ValueError("%s must be >= 0" % field)
    return float(value)


def validate_record(record, env=None):
    """Validate + normalize one provider record. Returns a clean
    record dict (external derived, defaults filled). Raises
    ValueError on any problem — including key material anywhere."""
    if not isinstance(record, dict):
        raise ValueError("provider record must be an object")
    unknown = set(record) - _ALLOWED_FIELDS
    if unknown:
        # A secret-named field gets the specific message; other
        # unknown fields are rejected so nothing unreviewed is
        # ever persisted.
        secret = sorted(k for k in unknown
                        if str(k).lower() in _SECRET_FIELD_NAMES)
        if secret:
            raise ValueError(
                "field %r must not be stored; use key_env (the "
                "environment variable name) instead" % secret[0])
        raise ValueError("unknown provider field(s): %s"
                         % ", ".join(sorted(str(k) for k in unknown)))
    name = record.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(
            "name must be 1-64 chars of letters/digits/._- "
            "starting alphanumeric")
    kind = record.get("kind") or "custom"
    if kind not in KINDS:
        raise ValueError("kind must be one of: %s" % ", ".join(KINDS))
    base = validate_base(record.get("base") or "")
    model = record.get("model") or ""
    if not isinstance(model, str) or len(model) > 200 or \
            any(ch.isspace() for ch in model):
        raise ValueError("model must be a whitespace-free string "
                         "(<=200 chars); empty means not yet chosen")
    key_env = record.get("key_env") or ""
    if not isinstance(key_env, str):
        raise ValueError("key_env must be a string")
    if key_env:
        if _looks_like_key(key_env) or \
                (len(key_env) > 40 and " " not in key_env):
            raise ValueError(
                "key_env looks like a raw API key; store only the "
                "environment variable NAME")
        if not _KEY_ENV_RE.match(key_env):
            raise ValueError(
                "key_env must be an environment variable name "
                "(A-Z, 0-9, _; starting with a letter or _)")
    role_hint = record.get("role_hint") or "any"
    if role_hint not in ROLE_HINTS:
        raise ValueError("role_hint must be one of: %s"
                         % ", ".join(ROLE_HINTS))
    context_limit = record.get("context_limit")
    if context_limit is not None:
        context_limit = _require_int(context_limit, "context_limit",
                                     minimum=1)
    capabilities = record.get("capabilities")
    if capabilities is not None:
        if not isinstance(capabilities, dict):
            raise ValueError("capabilities must be an object or null")
        try:
            json.dumps(capabilities)
        except (TypeError, ValueError):
            raise ValueError("capabilities must be JSON-serializable")
        capabilities = copy.deepcopy(capabilities)
    probed_at = record.get("probed_at")
    if probed_at is not None and (
            isinstance(probed_at, bool)
            or not isinstance(probed_at, (int, float))):
        raise ValueError("probed_at must be a number or null")
    out = {
        "name": name,
        "kind": kind,
        "base": base,
        "model": model,
        "key_env": key_env,
        "external": _derived_external(base),
        "allow_private_data": _require_bool(
            record.get("allow_private_data", False),
            "allow_private_data"),
        "allow_escalation_target": _require_bool(
            record.get("allow_escalation_target", True),
            "allow_escalation_target"),
        "priority": _require_int(record.get("priority", 100),
                                 "priority", minimum=0, maximum=10000),
        "context_limit": context_limit,
        "price_prompt_per_1k": _optional_price(
            record.get("price_prompt_per_1k"), "price_prompt_per_1k"),
        "price_completion_per_1k": _optional_price(
            record.get("price_completion_per_1k"),
            "price_completion_per_1k"),
        "role_hint": role_hint,
        "enabled": _require_bool(record.get("enabled", True),
                                 "enabled"),
        "capabilities": capabilities,
        "probed_at": probed_at,
    }
    _scan_for_key_material(out, key_env=key_env, env=env)
    return out


class ProviderStore:
    """JSON-backed operator provider registry (atomic, 0600)."""

    def __init__(self, path=None, env=None):
        self.path = path or default_store_path()
        self._env = env
        self._lock = threading.Lock()
        self._records = {}
        self._stamp = None
        self._load()

    # -- persistence --------------------------------------------------

    def _file_stamp(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _load(self):
        self._stamp = self._file_stamp()
        if self._stamp is None:
            self._records = {}
            return
        with open(self.path, encoding="utf-8") as f:
            try:
                raw = json.load(f)
            except ValueError as e:
                raise ValueError(
                    "providers file is corrupt (%s); refusing to "
                    "overwrite operator config" % self.path) from e
        entries = raw.get("providers") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            raise ValueError(
                "providers file has an unexpected shape (%s)"
                % self.path)
        records = {}
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            record = dict(entry)
            created = record.pop("created_at", None)
            updated = record.pop("updated_at", None)
            clean = validate_record(record, env=self._env)
            clean["created_at"] = created
            clean["updated_at"] = updated
            records[clean["name"]] = clean
        self._records = records

    def _refresh(self):
        if self._file_stamp() != self._stamp:
            self._load()

    def _save(self):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        payload = {"version": 1,
                   "providers": [self._records[name] for name in
                                 sorted(self._records)]}
        tmp = "%s.tmp-%d" % (self.path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._stamp = self._file_stamp()

    # -- CRUD ---------------------------------------------------------

    def list(self):
        """All records, priority order (then name). Deep copies."""
        with self._lock:
            self._refresh()
            ordered = sorted(self._records.values(),
                             key=lambda r: (r["priority"], r["name"]))
            return copy.deepcopy(ordered)

    def get(self, name):
        with self._lock:
            self._refresh()
            record = self._records.get(name)
            return copy.deepcopy(record) if record else None

    def upsert(self, record):
        """Validate and insert/update one record. Returns the
        stored record. An update that omits ``capabilities`` keeps
        the last probe result; ``created_at`` is preserved."""
        clean = validate_record(record, env=self._env)
        with self._lock:
            self._refresh()
            now = time.time()
            existing = self._records.get(clean["name"])
            if existing:
                clean["created_at"] = existing.get("created_at") or now
                if "capabilities" not in record:
                    clean["capabilities"] = existing.get("capabilities")
                    clean["probed_at"] = existing.get("probed_at")
            else:
                clean["created_at"] = now
            clean["updated_at"] = now
            self._records[clean["name"]] = clean
            self._save()
            return copy.deepcopy(clean)

    def delete(self, name):
        with self._lock:
            self._refresh()
            if name not in self._records:
                return False
            del self._records[name]
            self._save()
            return True

    def set_priority(self, name, priority):
        priority = _require_int(priority, "priority", minimum=0,
                                maximum=10000)
        with self._lock:
            self._refresh()
            record = self._records.get(name)
            if record is None:
                raise KeyError("no provider named %r" % name)
            record["priority"] = priority
            record["updated_at"] = time.time()
            self._save()
            return copy.deepcopy(record)

    # -- public view --------------------------------------------------

    def public_list(self):
        """UI-safe records: key_env NAME + key_configured bool only.
        No key material exists in a record, and this view is built
        field-by-field so nothing extra can leak."""
        env = os.environ if self._env is None else self._env
        out = []
        for record in self.list():
            out.append({
                "name": record["name"],
                "kind": record["kind"],
                "base": record["base"],
                "model": record["model"],
                "key_env": record["key_env"],
                "key_configured": bool(record["key_env"]
                                       and env.get(record["key_env"])),
                "external": record["external"],
                "allow_private_data": record["allow_private_data"],
                "allow_escalation_target":
                    record["allow_escalation_target"],
                "priority": record["priority"],
                "context_limit": record["context_limit"],
                "price_prompt_per_1k": record["price_prompt_per_1k"],
                "price_completion_per_1k":
                    record["price_completion_per_1k"],
                "role_hint": record["role_hint"],
                "enabled": record["enabled"],
                "capabilities": copy.deepcopy(record["capabilities"]),
                "probed_at": record["probed_at"],
            })
        return out

    # -- probing ------------------------------------------------------

    def test(self, name, timeout=15.0, probe_fn=None):
        """Probe one provider and persist the result.

        Returns the capability dict (see
        inference.model_capabilities) plus the provider name.
        Raises KeyError for an unknown provider. The stored
        capabilities are re-scanned for key material before saving.
        """
        record = self.get(name)
        if record is None:
            raise KeyError("no provider named %r" % name)
        probe = probe_fn or _inference.model_capabilities
        try:
            result = probe(record["base"], record["model"],
                           key_env=record["key_env"], timeout=timeout)
        except Exception as e:
            result = {"tool_calling": "unknown", "context_limit": None,
                      "structured_output": "unknown",
                      "latency_s": None,
                      "error": "probe failed: %s" % type(e).__name__,
                      "error_kind": None}
        if not isinstance(result, dict):
            result = {"tool_calling": "unknown", "context_limit": None,
                      "structured_output": "unknown",
                      "latency_s": None,
                      "error": "probe returned a malformed result",
                      "error_kind": None}
        stored = copy.deepcopy(result)
        _scan_for_key_material(stored, key_env=record["key_env"],
                               env=self._env, path="capabilities")
        with self._lock:
            self._refresh()
            current = self._records.get(name)
            if current is None:
                raise KeyError("no provider named %r" % name)
            current["capabilities"] = stored
            current["probed_at"] = time.time()
            current["updated_at"] = current["probed_at"]
            self._save()
        out = dict(stored)
        out["name"] = name
        return out

    # -- router bridge ------------------------------------------------

    def to_router_profiles(self, env=None, include_env=True):
        """Enabled, model-bearing records as ProviderProfiles in
        priority order, merged over router.default_profiles(env).
        Store wins on name conflict — a disabled store record also
        suppresses its env twin. Records with no model chosen yet
        are skipped (they cannot serve a call)."""
        profiles = []
        store_names = set()
        for record in self.list():
            store_names.add(record["name"])
            if not record["enabled"] or not record["model"]:
                continue
            context_limit = record["context_limit"]
            if context_limit is None and \
                    isinstance(record.get("capabilities"), dict):
                probed_ctx = record["capabilities"].get("context_limit")
                if isinstance(probed_ctx, int) \
                        and not isinstance(probed_ctx, bool) \
                        and probed_ctx > 0:
                    context_limit = probed_ctx
            kwargs = dict(
                key_env=record["key_env"], kind=record["kind"],
                external=record["external"],
                allow_private_data=record["allow_private_data"],
                allow_escalation_target=record["allow_escalation_target"],
                context_limit=context_limit,
                price_prompt_per_1k=record["price_prompt_per_1k"],
                price_completion_per_1k=record["price_completion_per_1k"],
                priority=record["priority"])
            try:
                # Role-aware router (Phase A.1): the operator's
                # role_hint becomes the profile role.
                profiles.append(ProviderProfile(
                    record["name"], record["base"], record["model"],
                    role=record["role_hint"], **kwargs))
            except TypeError:
                profiles.append(ProviderProfile(
                    record["name"], record["base"], record["model"],
                    **kwargs))
        if include_env:
            for profile in default_profiles(env):
                if profile.name not in store_names:
                    profiles.append(profile)
        profiles.sort(key=lambda p: (p.priority, p.name))
        return profiles

    # -- seeding ------------------------------------------------------

    def seed_defaults(self, health_fn=None, chat_port=None,
                      ollama_port=11434):
        """Create local_llama + ollama entries when absent (by kind
        and by name), pointed at detected endpoints. Operator
        edits are never overwritten. Returns the created records.
        The ollama entry is enabled only when a served model was
        detected; otherwise it waits, disabled, for the operator
        to pick a model."""
        created = []
        existing = self.list()
        kinds = {r["kind"] for r in existing}
        names = {r["name"] for r in existing}
        health = None

        def get_health():
            nonlocal health
            if health is None:
                if health_fn is not None:
                    health = health_fn()
                else:
                    health = _inference.service_health(
                        chat_port=chat_port, ollama_port=ollama_port)
            return health

        if "local_llama" not in kinds and "local" not in names:
            port = chat_port if chat_port is not None \
                else _config.chat_port()
            model = "local"
            context_limit = None
            try:
                entry = _config.effective_chat_model()
            except Exception:
                entry = None
            if entry and entry.get("file"):
                model = entry["file"]
                ctx = entry.get("context")
                if isinstance(ctx, int) and ctx > 0:
                    context_limit = ctx
            created.append(self.upsert({
                "name": "local", "kind": "local_llama",
                "base": "http://127.0.0.1:%d/v1" % port,
                "model": model, "key_env": "",
                "allow_private_data": True,
                "allow_escalation_target": True,
                "priority": 0, "context_limit": context_limit,
                "role_hint": "any", "enabled": True}))
        if "ollama" not in kinds and "ollama" not in names:
            ollama = get_health().get("ollama") or {}
            models = ollama.get("models") or []
            model = models[0] if models else ""
            created.append(self.upsert({
                "name": "ollama", "kind": "ollama",
                "base": "http://127.0.0.1:%d/v1" % ollama_port,
                "model": model, "key_env": "",
                "allow_private_data": True,
                "allow_escalation_target": True,
                "priority": 5, "role_hint": "any",
                "enabled": bool(model)}))
        return created
