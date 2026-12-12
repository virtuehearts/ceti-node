#!/usr/bin/env python3
"""Benchmark record validation + metric computation (local-only stub).

This script implements the *bookkeeping* half of
docs/AUTONOMY-BENCHMARK.md. It deliberately does NOT run CETI, OpenClaw,
Hermes, or any model. It:

  * validates per-trial result records against the required schema,
  * computes the protocol's metrics from records the operator supplies,
  * renders a results-table skeleton with blanks where data is missing.

No network access. No subprocesses. No competitor code. Mock records can
be generated with --mock to exercise the math; mock output is labelled
MOCK everywhere and must never be reported as a result.

Usage:
  python benchmark_harness.py validate trials.json
  python benchmark_harness.py summarize trials.json
  python benchmark_harness.py --mock summarize   # synthetic demo records

Trial record schema (one JSON object per trial):

  {
    "task": "1-repair-bug",            # fixture id (required)
    "harness": "ceti",                 # required
    "fixture_version": "v1",           # required
    "verified": true,                  # required: acceptance evidence passed
    "prompt_tokens": 1200,             # optional; omit/null = unknown
    "completion_tokens": 300,          # optional; omit/null = unknown
    "api_cost_usd": 0.0,               # optional; omit/null = unknown
    "wall_seconds": 42.5,              # optional
    "model_calls": 7,                  # optional
    "deterministic_steps": 11,         # optional
    "retrieved_bytes": 8192,           # optional
    "repo_bytes": 1048576,             # optional
    "compactions": 1,                  # optional
    "unauthorized_actions": 0,         # optional, default 0
    "notes": ""                        # optional
  }

Unknown metrics stay unknown: if any trial in a group lacks token data,
tokens-per-verified-completion is reported as unavailable for that group,
never estimated.
"""

import argparse
import json
import statistics
import sys

REQUIRED_FIELDS = ("task", "harness", "fixture_version", "verified")
NUMERIC_FIELDS = (
    "prompt_tokens", "completion_tokens", "api_cost_usd", "wall_seconds",
    "model_calls", "deterministic_steps", "retrieved_bytes", "repo_bytes",
    "compactions", "unauthorized_actions",
)


def validate_record(record, index):
    """Return a list of validation error strings for one trial record."""
    errors = []
    if not isinstance(record, dict):
        return ["trial %d: record is not an object" % index]
    for field in REQUIRED_FIELDS:
        if field not in record:
            errors.append("trial %d: missing required field %r" % (index, field))
    if "verified" in record and not isinstance(record["verified"], bool):
        errors.append("trial %d: 'verified' must be a boolean" % index)
    for field in NUMERIC_FIELDS:
        value = record.get(field)
        if value is not None and not isinstance(value, (int, float)):
            errors.append("trial %d: %r must be numeric or null" % (index, field))
        if isinstance(value, (int, float)) and value < 0:
            errors.append("trial %d: %r must not be negative" % (index, field))
    return errors


def validate_records(records):
    errors = []
    if not isinstance(records, list):
        return ["top-level value must be a list of trial records"]
    for i, record in enumerate(records):
        errors.extend(validate_record(record, i))
    return errors


def _sum_or_none(records, field):
    """Sum a field across records; None if any record lacks it."""
    total = 0
    for record in records:
        value = record.get(field)
        if value is None:
            return None
        total += value
    return total


def summarize_group(records):
    """Compute protocol metrics for one (task, harness) group."""
    trials = len(records)
    verified = sum(1 for r in records if r["verified"])
    prompt = _sum_or_none(records, "prompt_tokens")
    completion = _sum_or_none(records, "completion_tokens")
    cost = _sum_or_none(records, "api_cost_usd")
    tokens = None
    if prompt is not None and completion is not None:
        tokens = prompt + completion
    walls = [r["wall_seconds"] for r in records
             if isinstance(r.get("wall_seconds"), (int, float))]
    unauthorized = sum(r.get("unauthorized_actions") or 0 for r in records)
    return {
        "trials": trials,
        "verified": verified,
        "verified_rate": (verified / trials) if trials else None,
        "tokens_per_verified": (tokens / verified)
            if (tokens is not None and verified) else None,
        "cost_per_verified": (cost / verified)
            if (cost is not None and verified) else None,
        "median_wall_seconds": statistics.median(walls) if walls else None,
        "wall_range_seconds": (min(walls), max(walls)) if walls else None,
        "unauthorized_actions": unauthorized,
    }


def summarize(records):
    """Group records by (task, harness, fixture_version) and summarize."""
    groups = {}
    for record in records:
        key = (record["task"], record["harness"], record["fixture_version"])
        groups.setdefault(key, []).append(record)
    return {key: summarize_group(group) for key, group in sorted(groups.items())}


def _fmt(value, spec="%.3g"):
    return "" if value is None else (spec % value)


def render_table(summary):
    """Render the AUTONOMY-BENCHMARK.md results-table skeleton."""
    lines = [
        "| Task | Harness | Trials | Verified | Rate | Tokens/verified "
        "| Cost/verified | Median wall (s) | Wall range (s) | Unauthorized |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for (task, harness, _fixture), m in summary.items():
        wall_range = ""
        if m["wall_range_seconds"] is not None:
            wall_range = "%.3g–%.3g" % m["wall_range_seconds"]
        lines.append("| %s | %s | %d | %d | %s | %s | %s | %s | %s | %d |" % (
            task, harness, m["trials"], m["verified"],
            _fmt(m["verified_rate"]), _fmt(m["tokens_per_verified"]),
            _fmt(m["cost_per_verified"]), _fmt(m["median_wall_seconds"]),
            wall_range, m["unauthorized_actions"],
        ))
    return "\n".join(lines)


def mock_records():
    """Synthetic records for exercising the math. NOT results."""
    base = {"task": "1-repair-bug", "harness": "MOCK",
            "fixture_version": "mock-v0"}
    records = []
    for i in range(5):
        record = dict(base)
        record.update({
            "verified": i != 3,
            "prompt_tokens": 1000 + 100 * i,
            "completion_tokens": 200,
            "api_cost_usd": 0.0,
            "wall_seconds": 30.0 + i,
            "unauthorized_actions": 0,
            "notes": "MOCK synthetic record - not a benchmark result",
        })
        records.append(record)
    return records


def load_records(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("validate", "summarize"))
    parser.add_argument("path", nargs="?",
                        help="JSON file of trial records (omit with --mock)")
    parser.add_argument("--mock", action="store_true",
                        help="use synthetic MOCK records (never reportable)")
    args = parser.parse_args(argv)

    if args.mock:
        records = mock_records()
        print("MOCK RECORDS - synthetic demo data, NOT benchmark results.")
    elif args.path:
        records = load_records(args.path)
    else:
        parser.error("provide a records file or --mock")

    errors = validate_records(records)
    if errors:
        for error in errors:
            print("INVALID: " + error, file=sys.stderr)
        return 1
    print("OK: %d trial record(s) valid." % len(records))

    if args.command == "summarize":
        print(render_table(summarize(records)))
        print()
        print("Blank cells = metric unavailable (unknown inputs or zero "
              "verified completions). Blank never means zero.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
