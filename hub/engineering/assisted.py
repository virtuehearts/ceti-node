"""Assisted mode: Python assistance around the local model.

Design rule (Jero, 2026-12-15): Python handles format, routing,
validation, and bookkeeping; the model handles judgment. Assisted
mode raises *system-level* verified completion without touching
the bare-model skill metric (the two numbers are reported side by
side and never conflated):

* **Grammar-constrained tool calls** — on local llama.cpp
  providers the turn is constrained to a JSON envelope
  (``{"calls": [...]}`` or ``{"finish": "..."}``) via a JSON
  schema response format, so malformed tool syntax is impossible
  by construction and marker emission is moot. Providers without
  grammar support fall back to native tool calls plus the repair
  layer.
* **Repair layer** — lenient extraction of calls from imperfect
  content, schema validation, argument repair (harness-marker
  stripping inside argument strings, name mapping, type coercion,
  unambiguous fills), and error-specific re-prompts. Every repair
  is journaled as an event; repairs are harness actions, never
  hidden.
* **Criteria-met early exit + progress guard** — after each tool
  group, deterministically check whether the acceptance criteria
  are already satisfiable; finish (or direct the model to finish)
  instead of letting it wander. Two consecutive sterile groups
  trigger a stagnation directive, then escalation.
* **Deterministic first-step router** — mechanical objectives
  (read a named file, search for a string, run the tests,
  arithmetic, ...) get their obvious first step executed in
  Python, labelled deterministic with zero model tokens.
  Judgment steps stay with the model.

Flag-controlled (``assisted_mode`` in job config, default off).
With the flag off every path is byte-identical to today's
behavior. Mechanisms are general: nothing here is keyed to any
benchmark task; criteria come from the operator/planner as
always.
"""
import ast
import csv
import difflib
import hashlib
import io
import json
import os
import re
import uuid

from . import policy as _policy
from . import tools as _tools
from . import verifier as _verifier

MAX_CALLS_PER_TURN = 4
MAX_REPAIRS_PER_STEP = 2
MAX_FINISH_DIRECTIVES = 3
MAX_CONTEXT_RESETS_PER_TASK = 1
STAGNATION_DIRECTIVE_AT = 2
STAGNATION_PAUSE_AT = 4


# ---- flag -------------------------------------------------------------

def env_default_enabled(env=None):
    env = os.environ if env is None else env
    return str(env.get("CETI_ASSISTED_MODE") or "").strip().lower() in (
        "1", "true", "on", "yes")


def enabled_for(job):
    cfg = (job or {}).get("config") or {}
    return bool(cfg.get("assisted_mode"))


# ---- grammar envelope ---------------------------------------------------

def _tool_call_schema(schema):
    fn = (schema or {}).get("function") or {}
    return {"type": "object",
            "properties": {"tool": {"const": fn.get("name") or ""},
                           "arguments": fn.get("parameters") or {}},
            "required": ["tool", "arguments"],
            "additionalProperties": False}


def build_response_format(schemas):
    """JSON-schema response format constraining one assisted turn.

    The envelope is exactly one of ``{"calls": [...]}`` (1-4 tool
    calls, each validated against its tool's parameter schema by
    construction) or ``{"finish": "<summary>"}``.
    """
    variants = [_tool_call_schema(s) for s in (schemas or [])]
    return {"type": "json_schema",
            "json_schema": {
                "name": "assisted_turn",
                "schema": {
                    "type": "object",
                    "properties": {
                        "calls": {"type": "array", "minItems": 1,
                                  "maxItems": MAX_CALLS_PER_TURN,
                                  "items": {"anyOf": variants}},
                        "finish": {"type": "string"}},
                    "anyOf": [{"required": ["calls"]},
                              {"required": ["finish"]}],
                    "additionalProperties": False}}}


def build_finish_response_format():
    """Finish-only response format for directed-finish turns.

    When verification already confirms the criteria, the only
    correct turn is a finish summary. Constraining the turn to
    ``{"finish": "..."}`` removes the calls branch entirely, so
    the model cannot wander, re-call tools, or stall choosing
    between branches. Paired with a bounded max_tokens at the
    Router so a degenerate generation terminates quickly.
    """
    return {"type": "json_schema",
            "json_schema": {
                "name": "assisted_finish",
                "schema": {
                    "type": "object",
                    "properties": {
                        "finish": {"type": "string",
                                   "minLength": 1}},
                    "required": ["finish"],
                    "additionalProperties": False}}}


def build_calls_response_format(schemas):
    """Calls-only response format for directed tool turns.

    When finish attempts keep failing because evidence or
    work is missing, the only correct turn is tool calls.
    Constraining to ``{"calls": [...]}`` removes the finish
    branch so the model must act instead of re-stating prose.
    """
    variants = [_tool_call_schema(s) for s in (schemas or [])]
    return {"type": "json_schema",
            "json_schema": {
                "name": "assisted_calls",
                "schema": {
                    "type": "object",
                    "properties": {
                        "calls": {"type": "array", "minItems": 1,
                                  "maxItems": MAX_CALLS_PER_TURN,
                                  "items": {"anyOf": variants}}},
                    "required": ["calls"],
                    "additionalProperties": False}}}


def calls_contract_text(schemas):
    """System-prompt block for a directed tool turn."""
    names = []
    for schema in schemas or []:
        fn = (schema or {}).get("function") or {}
        if fn.get("name"):
            names.append(fn["name"])
    return ("[assisted mode] The task cannot finish yet: "
            "evidence or work is missing. Reply with exactly "
            "one JSON object: {\"calls\": [{\"tool\": \"<name>\", "
            "\"arguments\": {...}}]} using one or more of the "
            "offered tools (%s). Do not finish yet."
            % (", ".join(names) or "none"))


def finish_contract_text():
    """System-prompt block for a directed-finish turn."""
    return ("[assisted mode] The acceptance criteria are already "
            "verified. Respond with exactly one JSON object and "
            "nothing else:\n"
            '{"finish": "<one or two sentence summary stating '
            "the outcome and the key values from the evidence>\"}\n"
            "Do not call tools.")


FINISH_MAX_TOKENS = 320


def contract_text(schemas):
    """System-prompt block describing the assisted turn contract."""
    lines = [
        "[assisted mode] Respond with exactly one JSON object and "
        "nothing else.",
        'To call tools: {"calls": [{"tool": "<name>", '
        '"arguments": {...}}, ...]}',
        'To finish: {"finish": "<one or two sentence summary '
        "stating the outcome and the key values from the "
        'evidence>"}',
        "Available tools (name: description. Parameters as JSON "
        "Schema):"]
    for schema in schemas or []:
        fn = (schema or {}).get("function") or {}
        lines.append("- %s: %s Parameters: %s" % (
            fn.get("name") or "", fn.get("description") or "",
            json.dumps(fn.get("parameters") or {})))
    return "\n".join(lines)


def _mk_call(name, args):
    return {"id": "assist-" + uuid.uuid4().hex[:12], "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _envelope_call(item):
    if not isinstance(item, dict):
        return None
    name = item.get("tool") or item.get("name")
    args = item.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return None
    if not isinstance(name, str) or not isinstance(args, dict):
        return None
    return _mk_call(name, args)


def parse_envelope(content):
    """Constrained-turn JSON -> (calls, finish_text); ([], None) when not an envelope."""
    if not isinstance(content, str):
        return [], None
    text = content.strip()
    if not text.startswith("{"):
        return [], None
    try:
        obj = json.loads(text)
    except Exception:
        return [], None
    if not isinstance(obj, dict):
        return [], None
    if isinstance(obj.get("finish"), str) and "calls" not in obj:
        return [], obj["finish"]
    raw = obj.get("calls")
    if isinstance(raw, list) and raw:
        calls = []
        for item in raw:
            call = _envelope_call(item)
            if call:
                calls.append(call)
        if calls:
            return calls, None
    return [], None


# ---- repair layer ---------------------------------------------------------

def _balanced_objects(text):
    """Yield parsed dicts for each balanced {...} span in text."""
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j >= n:
            break
        try:
            obj = json.loads(text[i:j + 1])
        except Exception:
            obj = None
        if isinstance(obj, dict):
            yield obj
        i = j + 1


def _call_from_object(obj, by_name):
    """(call, inferred) — inferred marks arg-shape inference."""
    fn = obj.get("function") if isinstance(obj.get("function"), dict) \
        else obj
    name = fn.get("tool") or fn.get("name")
    args = fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = None
    if isinstance(name, str) and name in by_name \
            and isinstance(args, dict):
        return _mk_call(name, args), False
    # Arg-shape inference: a bare arguments object whose keys
    # cover exactly one tool's required set (and nothing outside
    # its properties) names that tool unambiguously.
    keys = set(obj.keys())
    if keys and "name" not in obj and "tool" not in obj \
            and "function" not in obj:
        matches = [s for s in by_name.values()
                   if set(s.required) <= keys <= set(s.properties)]
        if len(matches) == 1:
            return _mk_call(matches[0].name, dict(obj)), True
    return None, False


def extract_calls_lenient(content, specs):
    """Extract tool calls from imperfect content.

    Returns (calls, notes). Handles the grammar envelope,
    narration-wrapped JSON, missing markers/fences, and bare
    argument objects (tool inferred by unambiguous arg shape).
    """
    by_name = {s.name: s for s in specs or []}
    if not isinstance(content, str) or not content.strip() \
            or not by_name:
        return [], []
    env_calls, _finish = parse_envelope(content)
    if env_calls:
        return env_calls, ["envelope"]
    calls = []
    notes = []
    for obj in _balanced_objects(content):
        call, inferred = _call_from_object(obj, by_name)
        if call:
            calls.append(call)
            notes.append("%s:%s" % (
                "inferred" if inferred else "extracted",
                call["function"]["name"]))
        if len(calls) >= MAX_CALLS_PER_TURN:
            break
    return calls, notes


_SYNONYMS = {
    "file": "path", "filename": "path", "file_path": "path",
    "filepath": "path", "dir": "path", "directory": "path",
    "folder": "path", "cmd": "command", "shell": "command",
    "query": "pattern", "search": "pattern", "regex": "pattern",
    "msg": "message", "body": "content", "data": "content",
    "old": "old_text", "new": "new_text",
    "replacement": "new_text", "args": "argv",
    "arguments": "argv", "text": None,
}
_TEXT_TARGETS = ("content", "pattern", "message", "command",
                 "old_text")


def _coerce(value, prop):
    """Coerce value to the property type when unambiguous."""
    ptype = (prop or {}).get("type")
    if ptype == "integer":
        if isinstance(value, bool):
            return None, False
        if isinstance(value, int):
            return value, True
        if isinstance(value, float) and value.is_integer():
            return int(value), True
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
            return int(value.strip()), True
        return None, False
    if ptype == "number":
        if isinstance(value, bool):
            return None, False
        if isinstance(value, (int, float)):
            return value, True
        if isinstance(value, str):
            try:
                return float(value.strip()), True
            except ValueError:
                return None, False
        return None, False
    if ptype == "boolean":
        if isinstance(value, bool):
            return value, True
        if isinstance(value, str) and value.strip().lower() in (
                "true", "false"):
            return value.strip().lower() == "true", True
        if value in (0, 1) and isinstance(value, int):
            return bool(value), True
        return None, False
    if ptype == "string":
        if isinstance(value, str):
            return value, True
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value), True
        return None, False
    if ptype == "array":
        items = (prop or {}).get("items") or {}
        if isinstance(value, list):
            out = []
            for item in value:
                coerced, ok = _coerce(item, items) if items else (item, True)
                if not ok:
                    return None, False
                out.append(coerced)
            return out, True
        coerced, ok = _coerce(value, items) if items else (value, True)
        return ([coerced], True) if ok else (None, False)
    return value, True


# Harness/template markers that must never reach a tool inside an
# argument string. A model trained on a marker format can leak the
# marker into string content even under grammar constraint (the
# grammar fixes structure, not string contents) — observed live as
# a search pattern ending in a leaked tool-call marker. Stripping
# exact harness markers is format repair, not judgment: legitimate
# angle-bracket content (HTML, generics, comparisons) is untouched.
_MARKER_RE = re.compile(
    r"<\s*/?\s*(?:tool_call|tool_response|function_call)\s*>",
    re.I)
_CHAT_MARKERS = ("<|im_start|>", "<|im_end|>", "<|endoftext|>",
                 "<start_of_turn>", "<end_of_turn>")


def _strip_markers_text(text):
    cleaned = _MARKER_RE.sub("", text)
    for marker in _CHAT_MARKERS:
        cleaned = cleaned.replace(marker, "")
    if cleaned == text:
        return text, False
    # A marker leak corrupts the string's edges; internal
    # whitespace is content and stays.
    return cleaned.strip(), True


def strip_arg_markers(args, _path=""):
    """Strip harness markers from argument strings, recursively.

    Returns (cleaned_args, notes). Notes name the argument path
    each marker was stripped from, for the repair journal.
    """
    notes = []
    if isinstance(args, dict):
        out = {}
        for key, value in args.items():
            cleaned, sub = strip_arg_markers(
                value, "%s.%s" % (_path, key) if _path else str(key))
            out[key] = cleaned
            notes.extend(sub)
        return out, notes
    if isinstance(args, list):
        out = []
        for idx, value in enumerate(args):
            cleaned, sub = strip_arg_markers(
                value, "%s[%d]" % (_path, idx))
            out.append(cleaned)
            notes.extend(sub)
        return out, notes
    if isinstance(args, str):
        cleaned, hit = _strip_markers_text(args)
        if hit:
            notes.append("stripped harness marker from %s"
                         % (_path or "argument"))
        return cleaned, notes
    return args, notes


def _map_key(spec, key):
    """Map an unknown argument name to a schema field, or None."""
    if key in spec.properties:
        return key
    target = _SYNONYMS.get(key)
    if target and target in spec.properties:
        return target
    if key == "text":
        for candidate in _TEXT_TARGETS:
            if candidate in spec.properties:
                return candidate
    close = difflib.get_close_matches(key, list(spec.properties),
                                      n=1, cutoff=0.75)
    return close[0] if close else None


def repair_args(spec, args, context=None):
    """Validate + repair one call's arguments against its schema.

    Returns (repaired_args, repairs) on success or (None, error).
    Repairs: argument-name mapping, type coercion, dropping
    unmappable extras, and fills that are unambiguous from the
    task context (exactly one named existing file for a missing
    path; the extracted search term for a missing pattern).
    Judgment-bearing fields (content, messages, code) are never
    invented.
    """
    context = context or {}
    if not isinstance(args, dict):
        return None, "arguments must be a JSON object"
    args, marker_notes = strip_arg_markers(args)
    repairs = list(marker_notes)
    out = {}
    for key, value in args.items():
        mapped = _map_key(spec, str(key))
        if mapped is None:
            repairs.append("dropped unknown argument %r" % key)
            continue
        if mapped != key:
            repairs.append("renamed argument %r -> %r" % (key, mapped))
        coerced, ok = _coerce(value, spec.properties.get(mapped))
        if not ok:
            return None, "argument %s must be %s" % (
                mapped, (spec.properties.get(mapped) or {}).get("type"))
        if coerced != value:
            repairs.append("coerced %s to %s" % (
                mapped, (spec.properties.get(mapped) or {}).get("type")))
        out[mapped] = coerced
    for required in spec.required:
        if required not in out or out[required] is None:
            fill = None
            if required == "path":
                named = [p for p in (context.get("named_files") or [])]
                if len(named) == 1:
                    fill = named[0]
            elif required == "pattern":
                term = context.get("search_term")
                if term:
                    fill = term
            if fill is None:
                return None, "missing required argument: %s" % required
            out[required] = fill
            repairs.append("filled %s from task context" % required)
    try:
        _tools.validate_args(spec, out)
    except ValueError as exc:
        return None, str(exc)
    return out, repairs


def validate_call(spec, args):
    """Exact validation error for one call, or None when valid."""
    try:
        _tools.validate_args(spec, args or {})
        return None
    except ValueError as exc:
        return str(exc)


_INTENT_RE = re.compile(
    r"\b(i\s+(?:need|will|should|must|am going|'ll)|let me|now i|"
    r"first,?\s+i|i\s+am\s+going\s+to)\b[^.]{0,120}?"
    r"\b(read|write|create|edit|run|search|list|check|open|fix|"
    r"count|fetch|look|apply|count|inspect|delegate|verify)\b",
    re.I | re.S)


def clean_finish_text(text):
    """Strip harness markers leaked into a finish summary.

    Observed live: a finish summary reading "The checksum is
    </tool_call>." Marker leakage is format corruption in prose
    exactly as in argument strings; stripping is journaled by
    the caller. Returns (cleaned, stripped).
    """
    if not isinstance(text, str):
        return text, False
    return _strip_markers_text(text)


def is_degenerate_turn(content):
    """True when a turn carries no usable content.

    Observed live under grammar constraint: the model emits
    ``{`` + whitespace + ``}`` — valid JSON, no calls, no
    finish. That is a format failure, not a claim: it must
    reprompt under the repair budget instead of burning
    claim-check attempts on an empty summary.
    """
    if not isinstance(content, str):
        return True
    stripped = content.strip()
    if not stripped:
        return True
    if stripped in ("{}", "[]", "{", "}", "[", "]"):
        return True
    return all(ch in '{}[]"\',: \t\r\n' for ch in stripped)


def looks_like_narrated_intent(content):
    """True when prose announces an action but emits no call."""
    if not isinstance(content, str) or not content.strip():
        return False
    if len(content) > 4000:
        return False
    return bool(_INTENT_RE.search(content))


# ---- evidence + claim checks ---------------------------------------------

def _result_text(result):
    if not isinstance(result, dict):
        return str(result or "")
    parts = []
    for key in ("content", "stdout", "stderr", "output", "error",
                "path", "summary", "detail"):
        value = result.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    for key in ("files", "hits", "capabilities", "tools"):
        value = result.get(key)
        if value:
            parts.append(json.dumps(value, default=str)[:4000])
    if not parts:
        parts.append(json.dumps(result, default=str)[:4000])
    return "\n".join(parts)


def evidence_entries(store, job_id, task_id=None):
    """Finished tool results as (tool, text, journal_row) evidence."""
    entries = []
    for row in store.journal_list(job_id):
        if row.get("status") != "finished":
            continue
        if task_id and row.get("task_id") not in (task_id, None, ""):
            continue
        try:
            result = json.loads(row.get("result_json") or "{}")
        except Exception:
            continue
        entries.append((row.get("tool") or "", _result_text(result),
                        row))
    # Verification outcomes are independent evidence too: when
    # the latest verification round passes every non-text
    # criterion, "verification passed" is a grounded fact the
    # finish may state (text criteria asking for a pass
    # confirmation ground on the verifier's own rows, never
    # on model prose).
    try:
        verifications = store.list_verifications(job_id)
    except Exception:
        verifications = []
    if verifications:
        latest = {}
        for row in verifications:
            try:
                criterion = json.loads(
                    row.get("criterion_json") or "{}")
            except Exception:
                continue
            key = json.dumps(criterion, sort_keys=True)
            latest[key] = (criterion, bool(row.get("passed")))
        non_text = [(c, p) for c, p in latest.values()
                    if c.get("type") != "text_contains"]
        if non_text and all(p for _c, p in non_text):
            entries.append(("verification",
                            "verification passed", {}))
    return entries


def _criterion_line(criterion):
    ctype = criterion.get("type") or "criterion"
    bits = [ctype]
    for key in ("path", "text", "command"):
        value = criterion.get(key)
        if value:
            bits.append("%s=%s" % (key, str(value)[:80]))
    return " ".join(bits)


def reset_digest(objective, criteria, pending, evidence):
    """Compact state summary for a context reset.

    Built only from the objective, the operator/planner criteria,
    and journaled tool evidence — nothing task-keyed. Pending
    criteria are named so the fresh context starts aimed at what
    is actually unmet; the last evidence lines carry the facts
    the model had already gathered before its turns degenerated.
    """
    lines = ["Objective: %s" % str(objective or "")[:300]]
    pending = list(pending or [])
    if pending:
        lines.append("Unmet criteria:")
        for criterion in pending[:8]:
            lines.append("- %s" % _criterion_line(criterion))
    else:
        lines.append("Unmet criteria: none cheap-checkable; "
                     "verification decides.")
    tail = list(evidence or [])[-4:]
    if tail:
        lines.append("Evidence gathered so far:")
        for tool, text, _row in tail:
            lines.append("- %s: %s" % (tool or "tool",
                                       str(text or "")[:300]))
    return "\n".join(lines)


def _numbers_in(text):
    out = []
    for match in re.finditer(r"-?\d+(?:\.\d+)?",
                             str(text or "").replace(",", "")):
        try:
            out.append(float(match.group(0)))
        except ValueError:
            continue
    return out


def needle_in_text(needle, text):
    """Numeric-aware containment: numbers match by value, text by
    case-insensitive substring."""
    if needle is None:
        return False
    needle = str(needle)
    try:
        value = float(needle)
    except ValueError:
        return needle.lower() in str(text or "").lower()
    return any(abs(v - value) <= 1e-9 for v in _numbers_in(text))


def text_criteria(criteria):
    out = []
    for criterion in _verifier.normalize_criteria(criteria):
        if criterion.get("type") == "text_contains":
            out.append(criterion)
    return out


def claim_check(claim, criteria, evidence):
    """Check text criteria against claim + gathered evidence.

    Returns (ok, problems); each problem names the needle and
    whether it is missing from the claim, from the evidence, or
    both. A text criterion is satisfied only when the claim
    states the value AND a finished tool result grounds it —
    model prose alone never completes an answer task.
    """
    ev_text = "\n".join(text for _tool, text, _row in evidence)
    problems = []
    for criterion in text_criteria(criteria):
        needle = criterion.get("text") or ""
        in_claim = needle_in_text(needle, claim or "")
        in_evidence = needle_in_text(needle, ev_text)
        if not (in_claim and in_evidence):
            problems.append({"needle": needle,
                             "in_claim": in_claim,
                             "in_evidence": in_evidence})
    return (not problems), problems


def ground_text_criteria(store, job_id, task_id, criteria, evidence):
    """Write evidence rows for text criteria grounded in tool results.

    The verifier's text_contains check requires a stored evidence
    row; finished tool results are independent evidence, so each
    grounded needle gets a row citing the journal result that
    contains it. Returns the set of grounded needles.
    """
    grounded = set()
    existing = set()
    for ev in store.list_evidence(job_id, task_id or None):
        if ev.get("kind") == "assisted:tool_evidence":
            existing.add((ev.get("data") or {}).get("needle"))
    for criterion in text_criteria(criteria):
        needle = criterion.get("text") or ""
        if needle in existing:
            grounded.add(needle)
            continue
        for tool, text, row in evidence:
            if needle_in_text(needle, text):
                store.add_evidence(
                    job_id, "assisted:tool_evidence",
                    detail="tool evidence contains %r (%s result %s)"
                           % (needle, tool,
                              (row.get("result_hash") or "")[:12]),
                    path="", sha256=row.get("result_hash") or "",
                    task_id=task_id,
                    data={"needle": needle, "tool": tool,
                          "journal_id": row.get("id")})
                grounded.add(needle)
                break
    return grounded


def evidence_line_for(needle, evidence, max_chars=240):
    """Shortest tool-result line that grounds ``needle``.

    The line comes verbatim from a finished tool result, so a
    finish composed from it states only what the evidence
    shows. Returns "" when no evidence line carries the needle.
    """
    best = ""
    for _tool, text, _row in evidence or []:
        for line in str(text or "").splitlines():
            line = line.strip()
            if not line or len(line) > max_chars:
                continue
            if needle_in_text(needle, line):
                if not best or len(line) < len(best):
                    best = line
    if best:
        return best
    # Long single-line results (JSON blobs) carry the needle
    # without a short line: quote a bounded verbatim window
    # around the occurrence instead of giving up.
    needle_text = str(needle or "")
    if not needle_text:
        return ""
    for _tool, text, _row in evidence or []:
        haystack = str(text or "")
        idx = haystack.lower().find(needle_text.lower())
        if idx < 0:
            continue
        start = max(0, idx - 100)
        end = min(len(haystack), idx + len(needle_text) + 100)
        return haystack[start:end].replace("\n", " ").strip()
    return ""


def compose_grounded_finish(criteria, evidence, verifier_results):
    """Deterministic finish text from verified evidence.

    Used only after the independent verifier has passed every
    criterion and the model could not state the answer itself
    (directives exhausted, or the provider died at the finish
    turn). Each text criterion contributes the evidence line
    that grounds it; other criteria contribute their verifier
    detail. Returns "" when any text criterion has no grounding
    evidence line, so the caller never fabricates a value.
    """
    parts = []
    for criterion in text_criteria(criteria):
        needle = criterion.get("text") or ""
        line = evidence_line_for(needle, evidence)
        if not line:
            return ""
        parts.append(line)
    for result in verifier_results or []:
        criterion = result.get("criterion") or {}
        if criterion.get("type") == "text_contains":
            continue
        detail = (result.get("detail") or "").strip()
        if detail:
            parts.append(detail)
    if not parts:
        return ""
    return ("Verified complete from gathered evidence. "
            + " ".join(parts))[:1500]


def cheap_criteria_state(store, job_id, workspace, criteria, evidence,
                         journal):
    """Criteria satisfaction without executing commands.

    Returns (maybe_satisfied, pending). File and text criteria
    are checked directly; command/capability/receipt criteria
    are "authoritative-checkable" (pending only until the real
    verifier runs). Manual/approval criteria are never
    cheap-satisfied.
    """
    ev_text = "\n".join(text for _tool, text, _row in evidence)
    pending = []
    for criterion in _verifier.normalize_criteria(criteria):
        ctype = criterion.get("type") or ""
        satisfied = False
        checkable = False
        if ctype in ("file_exists", "artifact_exists"):
            try:
                full = _policy.confined_path(
                    workspace, criterion.get("path") or "",
                    must_exist=True)
                satisfied = os.path.isfile(full)
            except (ValueError, OSError):
                satisfied = False
        elif ctype in ("file_contains", "file_not_contains"):
            try:
                full = _policy.confined_path(
                    workspace, criterion.get("path") or "",
                    must_exist=True)
                with open(full, encoding="utf-8",
                          errors="replace") as f:
                    found = (criterion.get("text") or "") in f.read()
                satisfied = found if ctype == "file_contains" \
                    else not found
            except (ValueError, OSError):
                satisfied = False
        elif ctype == "text_contains":
            satisfied = needle_in_text(criterion.get("text") or "",
                                       ev_text)
        elif ctype == "command_exit_zero":
            # Satisfied cheaply when a test/command execution
            # finished ok and no mutating execution followed it.
            satisfied = _command_evidence_ok(journal)
            checkable = not satisfied
        elif ctype in ("capability_present", "receipt_verified",
                       "artifact_hash"):
            checkable = True
        else:
            satisfied = False
        if not satisfied and not checkable:
            pending.append(criterion)
        elif checkable:
            pending.append(criterion)
    hard_pending = [c for c in pending
                    if c.get("type") not in (
                        "command_exit_zero", "capability_present",
                        "receipt_verified", "artifact_hash")]
    return (not hard_pending), pending


def _command_evidence_ok(journal):
    last_test_ok = False
    for row in journal or []:
        if row.get("status") != "finished":
            continue
        tool = row.get("tool") or ""
        try:
            result = json.loads(row.get("result_json") or "{}")
        except Exception:
            result = {}
        if tool in ("run_tests", "run_command", "run_console",
                    "run_build"):
            last_test_ok = bool(result.get("ok")) and \
                result.get("exit_code") in (0, None)
        elif tool in ("write_file", "edit_file", "patch_file",
                      "create_artifact", "run_python",
                      "git_commit"):
            last_test_ok = False
    return last_test_ok


def unmet_criteria_hints(store, job_id, workspace, criteria,
                         evidence, journal):
    """Concrete next-action hints for unmet criteria.

    Used by the progress guard: a generic "take a different
    action" directive does not break a read/list loop; naming
    the missing file or evidence does.
    """
    _maybe, pending = cheap_criteria_state(
        store, job_id, workspace, criteria, evidence, journal)
    hints = []
    for criterion in pending:
        ctype = criterion.get("type") or ""
        path = criterion.get("path") or ""
        text = criterion.get("text") or ""
        if ctype in ("file_exists", "artifact_exists"):
            hints.append("file %r does not exist yet; create "
                         "it (write_file)" % path)
        elif ctype == "file_contains":
            hints.append("file %r must contain %r; write or "
                         "edit it" % (path, text))
        elif ctype == "file_not_contains":
            hints.append("file %r must not contain %r; edit it"
                         % (path, text))
        elif ctype == "text_contains":
            hints.append("no evidence yet for %r; gather it "
                         "with a tool" % text)
        elif ctype == "command_exit_zero":
            hints.append("run the tests/command so it exits "
                         "zero")
        else:
            hints.append("criterion %s is unmet" % ctype)
    return hints


def workspace_signature(workspace, max_files=200):
    """Content signature of the workspace (progress detection)."""
    digest = hashlib.sha256()
    count = 0
    for base, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in sorted(files):
            path = os.path.join(base, name)
            if os.path.islink(path):
                continue
            rel = os.path.relpath(path, workspace).replace(os.sep, "/")
            try:
                with open(path, "rb") as f:
                    file_hash = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                continue
            digest.update(("%s:%s\n" % (rel, file_hash)).encode())
            count += 1
            if count >= max_files:
                return digest.hexdigest()
    return digest.hexdigest()


# ---- deterministic router -------------------------------------------------

_ARITH_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant,
                ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv,
                ast.Mod, ast.Pow, ast.USub, ast.UAdd, ast.Load)


def eval_arithmetic(expr):
    """Whitelisted arithmetic evaluation; None when not pure math."""
    try:
        tree = ast.parse(str(expr), mode="eval")
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, _ARITH_NODES):
            return None
        if isinstance(node, ast.Constant) and not isinstance(
                node.value, (int, float)):
            return None
        if isinstance(node, ast.Pow):
            return None  # exponentiation excluded (DoS-shaped)
    try:
        value = eval(compile(tree, "<assisted-arithmetic>", "eval"),
                     {"__builtins__": {}}, {})
    except Exception:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


_PATH_RE = re.compile(r"[\w][\w./-]*\.[A-Za-z]{1,6}\b")
_DIR_RE = re.compile(r"\b([\w][\w./-]*)/\b")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_QUOTED_RE = re.compile(r"[\"'`]([^\"'`]{2,80})[\"'`]")
_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")


def _workspace_files(workspace):
    out = []
    for base, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in files:
            out.append(os.path.relpath(os.path.join(base, name),
                                       workspace).replace(os.sep, "/"))
    return out


def named_paths(text, workspace):
    """Workspace-relative paths (files or dirs) named in text."""
    files = _workspace_files(workspace)
    file_set = set(files)
    dirs = set()
    for rel in files:
        parts = rel.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    found = []
    for match in _PATH_RE.finditer(text or ""):
        token = match.group(0).strip("./")
        if token in file_set and token not in found:
            found.append(token)
    for match in _DIR_RE.finditer(text or ""):
        token = match.group(1).strip("./")
        if token in dirs and token not in found:
            found.append(token)
    # Bare directory words ("the docs folder", "in reports").
    for word in re.findall(r"\b(?:the|in|from|under)\s+([\w-]+)\s+"
                           r"(?:folder|directory|dir)\b", text or "",
                           re.I):
        if word in dirs and word not in found:
            found.append(word)
    return found


def _search_term(text):
    quoted = _QUOTED_RE.search(text or "")
    if quoted:
        return quoted.group(1)
    for pattern in (
            r"\bdefines?\s+(?:the\s+)?(?:function\s+)?([A-Za-z_]\w*)",
            r"\bfunction\s+([A-Za-z_]\w*)",
            r"\bmentions?\s+(?:the\s+)?([A-Za-z][\w -]{1,40}?)(?:\s+schedule|\s+in\b|[.,]|$)",
            r"\bcontaining\s+(?:the\s+word\s+)?([A-Za-z][\w-]*)",
            r"\bcontains?\s+(?:the\s+word\s+)?([A-Za-z][\w-]*)",
            r"\bsearch(?:\s+the\s+\w+)?\s+for\s+([A-Za-z_][\w-]*)",
            r"\bnamed\s+([A-Za-z_][\w-]*)"):
        match = re.search(pattern, text or "", re.I)
        if match:
            return match.group(1).strip()
    if re.search(r"\bTODO\b", text or ""):
        return "TODO"
    return None


def _arithmetic_span(text):
    match = re.search(r"[-+*/().\d][-+*/().\d\s]{2,}[-+*/().\d]",
                      text or "")
    if not match:
        return None
    span = match.group(0).strip()
    if not re.search(r"\d\s*[-+*/]\s*\d", span):
        return None
    return span


def _extract_unified_diff(text, workspace, path):
    """Extract the first unified-diff block from objective text.

    The objective text concatenates goal/title/description, so
    a supplied diff can be followed (even glued mid-line) by
    repeated prose. Collect only hunk lines, then repair
    context/removal lines polluted by glued prose by matching
    them against the target file's actual lines (patch fuzz).
    Returns the diff text or None.
    """
    lines = (text or "").splitlines()
    start = None
    for idx, line in enumerate(lines):
        if re.match(r"@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", line):
            start = idx
            break
    if start is None:
        return None
    block = []
    for line in lines[start:]:
        if re.match(r"@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", line) \
                or line[:1] in (" ", "+", "-", "\\"):
            block.append(line)
        else:
            break
    try:
        with open(os.path.join(workspace, path), encoding="utf-8",
                  errors="replace") as f:
            file_lines = f.read().splitlines()
    except OSError:
        file_lines = []
    cleaned = []
    for line in block:
        if line[:1] in (" ", "-") and file_lines:
            content = line[1:]
            if content not in file_lines:
                prefix = max(
                    (fl for fl in file_lines
                     if fl and content.startswith(fl)),
                    key=len, default=None)
                if prefix is not None:
                    line = line[:1] + prefix
        cleaned.append(line)
    return "\n".join(cleaned) + "\n"


def _csv_aggregate_step(text, path, workspace):
    """Templated Python aggregate over a CSV column, or None."""
    lowered = (text or "").lower()
    op = None
    for word, candidate in (("highest", "max"), ("largest", "max"),
                            ("maximum", "max"), ("max", "max"),
                            ("lowest", "min"), ("smallest", "min"),
                            ("minimum", "min"), ("min", "min"),
                            ("total", "sum"), ("sum", "sum"),
                            ("average", "mean"), ("mean", "mean")):
        if re.search(r"\b%s\b" % word, lowered):
            op = candidate
            break
    if not op:
        return None
    try:
        with open(os.path.join(workspace, path), encoding="utf-8",
                  errors="replace") as f:
            rows = list(csv.reader(io.StringIO(f.read(200000))))
    except OSError:
        return None
    if len(rows) < 2:
        return None
    header = [h.strip() for h in rows[0]]
    numeric_cols = []
    for idx, name in enumerate(header):
        values = []
        for row in rows[1:]:
            if idx < len(row):
                try:
                    values.append(float(row[idx]))
                except ValueError:
                    pass
        if values:
            numeric_cols.append((idx, name, values))
    if not numeric_cols:
        return None
    chosen = None
    for idx, name, values in numeric_cols:
        if name and name.lower() in lowered:
            chosen = (idx, name, values)
            break
    if chosen is None and len(numeric_cols) == 1:
        chosen = numeric_cols[0]
    if chosen is None:
        return None
    _idx, name, values = chosen
    code = ("import csv\n"
            "rows = list(csv.DictReader(open(%r)))\n"
            "vals = [float(r[%r]) for r in rows]\n"
            "print(%s(vals))\n" % (path, name, op))
    if op == "mean":
        code = ("import csv\n"
                "rows = list(csv.DictReader(open(%r)))\n"
                "vals = [float(r[%r]) for r in rows]\n"
                "print(sum(vals) / len(vals))\n" % (path, name))
    return _mk_call("run_python", {"code": code})


_DIAGNOSE_MAP = (
    ("host memory", "host_memory"), ("memory", "host_memory"),
    ("host cpu", "host_cpu"), ("cpu", "host_cpu"),
    ("gpu", "gpu"), ("adb", "adb_devices"),
    ("partition", "partitions"), ("kernel", "kernel"),
    ("mount", "mounts"), ("build", "build"),
)


def classify_objective(text, workspace, criteria=None):
    """Classify a mechanical objective -> deterministic first steps.

    Returns {"kind", "steps", "rationale", "search_term"} or None.
    Conservative: fires only on confident mechanical forms.
    Judgment work (what to write, what edit to make) never
    classifies.
    """
    text = str(text or "")
    lowered = text.lower()
    paths = named_paths(text, workspace)
    files = [p for p in paths
             if os.path.isfile(os.path.join(workspace, p))]
    dirs = [p for p in paths
            if os.path.isdir(os.path.join(workspace, p))]

    # Pure arithmetic question (no file/tool nouns).
    if re.search(r"\b(what is|calculate|compute|evaluate)\b", lowered) \
            and not re.search(r"\b(file|read|run|search|code|test|"
                              r"script|folder)\b", lowered):
        span = _arithmetic_span(text)
        if span:
            value = eval_arithmetic(span)
            if value is not None:
                return {"kind": "arithmetic",
                        "steps": [_mk_call(
                            "run_python",
                            {"code": "print(%s)" % span})],
                        "rationale": "pure arithmetic evaluated "
                                     "in Python: %s" % span,
                        "search_term": None}

    # Apply a supplied unified diff.
    if "@@ " in text and files:
        diff = _extract_unified_diff(text, workspace, files[0])
        if diff:
            return {"kind": "apply_diff",
                    "steps": [_mk_call("patch_file",
                                       {"path": files[0],
                                        "diff": diff})],
                    "rationale": "objective supplies a unified diff "
                                 "for %s" % files[0],
                    "search_term": None}

    # Fetch a named URL.
    url_match = _URL_RE.search(text)
    if url_match and re.search(r"\b(fetch|get|open|check)\b", lowered):
        return {"kind": "fetch_url",
                "steps": [_mk_call("fetch_url",
                                   {"url": url_match.group(0)})],
                "rationale": "objective names a URL to fetch",
                "search_term": None}

    # Git inspection (status + diff + log are mechanical gathering).
    if re.search(r"\bgit\b", lowered) and re.search(
            r"\b(changed|status|diff|log|history|commit|inspect)\b",
            lowered) and not re.search(
            r"\b(commit\s+the|make\s+a\s+commit|change\s+\w+\s+in)\b",
            lowered):
        return {"kind": "git_inspect",
                "steps": [_mk_call("git_status", {}),
                          _mk_call("git_diff", {"full": True}),
                          _mk_call("git_log", {"limit": 5})],
                "rationale": "git inspection is mechanical "
                             "information gathering",
                "search_term": None}

    # Run the tests (explicit request or reported failures).
    if re.search(r"\b(run|rerun|verify by running)\b[^.]{0,40}"
                 r"\btests?\b", lowered) or re.search(
            r"\btests?\s+(are\s+)?failing\b", lowered) or re.search(
            r"\btest suite\b", lowered):
        steps = []
        rationale = "running the test suite is mechanical diagnosis"
        if files and re.search(
                r"\b(fix|edit|change|update|modify|repair)\b",
                lowered):
            # Reading the named files before editing them is
            # mechanical preparation; the edit itself stays
            # judgment. Read first: it needs no sandbox and
            # grounds the model's fix in the actual code.
            steps.extend(_mk_call("read_file", {"path": path})
                         for path in files[:2])
            rationale = ("reading the named files is mechanical "
                         "preparation; " + rationale)
        steps.append(_mk_call("run_tests", {}))
        return {"kind": "run_tests",
                "steps": steps,
                "rationale": rationale,
                "search_term": None}

    # Host diagnostic by keyword.
    if re.search(r"\bdiagnostic|diagnose\b", lowered):
        for keyword, check in _DIAGNOSE_MAP:
            if keyword in lowered:
                return {"kind": "diagnose",
                        "steps": [_mk_call("diagnose",
                                           {"check": check})],
                        "rationale": "named diagnostic check %s"
                                     % check,
                        "search_term": None}

    # List workspace skills.
    if re.search(r"\blist\b[^.]{0,30}\bskills\b", lowered):
        return {"kind": "list_skills",
                "steps": [_mk_call("list_skills", {})],
                "rationale": "listing skills is mechanical",
                "search_term": None}

    # Detect capability availability.
    if re.search(r"\bdetect\b|\bavailable\b|\binstalled\b", lowered):
        from . import capabilities as _capabilities
        names = [name for name in sorted(_capabilities.REGISTRY)
                 if re.search(r"\b%s\b" % re.escape(name), lowered)]
        if names:
            return {"kind": "detect_capabilities",
                    "steps": [_mk_call("detect_capabilities",
                                       {"names": names})],
                    "rationale": "capability detection is "
                                 "deterministic probing",
                    "search_term": None}

    # Count lines containing a word in a named file.
    count_match = re.search(
        r"\bcount\b[^.]{0,80}?\blines?\b[^.]{0,60}?"
        r"\bcontain(?:s|ing)?\b\s+(?:the\s+word\s+)?([A-Za-z][\w-]*)",
        text, re.I)
    if count_match and files:
        word = count_match.group(1)
        target = files[0]
        if re.search(r"\bshell\b|\bconsole\b|\bcommand\b", lowered):
            command = "grep -c -- %s %s" % (
                _shell_quote(word), _shell_quote(target))
            return {"kind": "count_lines",
                    "steps": [_mk_call("run_console",
                                       {"command": command})],
                    "rationale": "counting matching lines is "
                                 "mechanical",
                    "search_term": word}
        code = ("lines = open(%r).read().splitlines()\n"
                "print(sum(1 for ln in lines if %r in ln))\n"
                % (target, word))
        return {"kind": "count_lines",
                "steps": [_mk_call("run_python", {"code": code})],
                "rationale": "counting matching lines is mechanical",
                "search_term": word}

    # Find the file that mentions/defines X (search, then read hit).
    term = _search_term(text)
    find_shaped = bool(re.search(
        r"\b(find|which file|search|look through|look in)\b", lowered))
    if term and find_shaped and re.search(
            r"\b(mentions?|defines?|contains?|search|find)\b", lowered):
        args = {"pattern": term}
        if dirs:
            args["path"] = dirs[0]
        return {"kind": "find_file",
                "steps": [_mk_call("search_code", args)],
                "rationale": "locating %r is mechanical search"
                             % term,
                "search_term": term}

    # Run a named script (with an explicit argument phrase).
    script = next((p for p in files if p.endswith(".py")), None)
    if script and re.search(r"\brun\b", lowered):
        argv = []
        arg_match = re.search(
            r"\bwith\s+(?:the\s+)?(?:name\s+)?([A-Za-z][\w-]*)\s+"
            r"as\s+(?:its|the)\s+argument\b", text, re.I) or re.search(
            r"\barguments?\s*[:=]\s*([A-Za-z][\w-]*)", text, re.I)
        if arg_match:
            argv = [arg_match.group(1)]
        return {"kind": "run_script",
                "steps": [_mk_call("run_python",
                                   {"path": script, "argv": argv})],
                "rationale": "running the named script is "
                             "mechanical execution",
                "search_term": None}

    # Read a named existing file (+ optional CSV aggregate).
    # Reading before editing is mechanical preparation, so
    # change/edit objectives naming an existing file also read
    # it first. A named path whose parent exists but which is
    # itself missing still gets the read attempt: the journaled
    # failure triggers the deterministic list-the-parent
    # recovery, and choosing the right file stays judgment.
    read_shaped = bool(re.search(
        r"\b(read|tell me|what|find|report|show|change|edit|fix|"
        r"update|modify|confirm)\b", lowered))
    if files and read_shaped:
        target = files[0]
        tool = "read_document" if target.lower().endswith(
            (".pdf", ".csv")) else "read_file"
        steps = [_mk_call(tool, {"path": target})]
        rationale = "reading the named file is mechanical"
        if target.lower().endswith(".csv"):
            aggregate = _csv_aggregate_step(text, target, workspace)
            if aggregate:
                steps.append(aggregate)
                rationale += "; tabular aggregate computed in Python"
        return {"kind": "read_file", "steps": steps,
                "rationale": rationale,
                "search_term": term}
    if read_shaped:
        for match in _PATH_RE.finditer(text):
            token = match.group(0).strip("./")
            parent = os.path.dirname(token)
            parent_dir = os.path.join(workspace, parent) \
                if parent else workspace
            if parent_dir and os.path.isdir(parent_dir):
                return {"kind": "read_file",
                        "steps": [_mk_call("read_file",
                                           {"path": token})],
                        "rationale": "reading the named file is "
                                     "mechanical (miss triggers "
                                     "list-the-parent recovery)",
                        "search_term": term}

    # List a named folder.
    if dirs and re.search(r"\b(list|look|show|through)\b", lowered):
        return {"kind": "list_files",
                "steps": [_mk_call("list_files", {"path": dirs[0]})],
                "rationale": "listing the named folder is mechanical",
                "search_term": term}

    return None


def _shell_quote(token):
    return "'" + str(token).replace("'", "'\\''") + "'"


def followup_steps(classification, step_results, text="",
                   workspace=""):
    """Dependent deterministic steps after a router step group.

    find_file: read the first search hit's file when all hits
    share one file (locating was mechanical; choosing among
    several files stays with the model). list_skills: read the
    named skill's SKILL.md when the objective names one skill
    and its file exists.
    """
    if not classification:
        return []
    kind = classification.get("kind")
    if kind == "list_skills" and workspace:
        match = re.search(r"\b(?:the\s+)?([\w-]+)\s+skill\b",
                          text or "", re.I)
        if match:
            candidate = "skills/%s/SKILL.md" % match.group(1)
            if os.path.isfile(os.path.join(workspace, candidate)):
                return [_mk_call("read_file", {"path": candidate})]
        return []
    if kind == "run_tests" and workspace:
        # After a test run (pass, fail, or sandbox error), read
        # named existing files the objective points at that
        # have not been read yet: the fix judgment needs the
        # code in context.
        read_paths = set()
        for tool, result_text, _row in step_results or []:
            if tool in ("read_file", "read_document"):
                for match in re.finditer(
                        r'"path":\s*"([^"]+)"', result_text or ""):
                    read_paths.add(match.group(1))
        steps = []
        for path in named_paths(text or "", workspace):
            if path in read_paths:
                continue
            if os.path.isfile(os.path.join(workspace, path)):
                steps.append(_mk_call("read_file", {"path": path}))
            if len(steps) >= 2:
                break
        return steps
    if kind != "find_file":
        return []
    hit_files = []
    for _tool, text, _row in step_results or []:
        for match in re.finditer(r'"path":\s*"([^"]+)"', text):
            if match.group(1) not in hit_files:
                hit_files.append(match.group(1))
    if len(hit_files) == 1:
        return [_mk_call("read_file", {"path": hit_files[0]})]
    return []


def recovery_step(tool_name, args, result, done_paths):
    """Mechanical recovery after a named-file read misses.

    Returns a list_files call for the parent directory (once per
    path), or None. Choosing the right file from the listing
    stays with the model.
    """
    if tool_name not in ("read_file", "read_document"):
        return None
    if not isinstance(result, dict) or result.get("ok"):
        return None
    error = str(result.get("error") or "")
    if not re.search(r"no such file|not found|does not exist",
                     error, re.I):
        return None
    path = (args or {}).get("path") or ""
    if not path or path in done_paths:
        return None
    parent = os.path.dirname(path) or "."
    return _mk_call("list_files", {"path": parent})
