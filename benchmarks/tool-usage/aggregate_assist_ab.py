#!/usr/bin/env python3
"""Aggregate the assist A/B result JSON into a compact OFF vs ON table.

Prints aggregates only (per-task pass lines + condition totals). Wall times
are parsed from the runner log's `wall=Ns` lines, matched by order per
condition section.
"""
import json
import re
import sys
from pathlib import Path

RESULT = Path("benchmarks/tool-usage/results/assist-ab-qwen3b-base-1797245782.json")
LOG = Path("benchmarks/tool-usage/results/assist-ab-base-suite.log")


def wall_times():
    """Return {condition: {task_id: seconds}} from log task headers + wall lines."""
    walls = {}
    cond = None
    task = None
    if not LOG.exists():
        return walls
    for line in LOG.read_text(errors="replace").splitlines():
        m = re.search(r"== \[(off|on)\] suite (t\d+)", line)
        if m:
            cond, task = m.group(1), m.group(2)
            continue
        m = re.search(r"wall=(\d+)s", line)
        if m and cond and task:
            walls.setdefault(cond, {})[task] = int(m.group(1))
    return walls


def main():
    d = json.loads(RESULT.read_text())
    walls = wall_times()
    out = {}
    for cond, c in d["conditions"].items():
        rows = []
        if isinstance(c, dict):
            for k in ("tasks", "rows", "results", "suite"):
                v = c.get(k)
                if isinstance(v, list):
                    rows = [x for x in v if isinstance(x, dict)]
                    break
                if isinstance(v, dict):
                    rows = [x for x in v.values() if isinstance(x, dict)]
                    break
            else:
                rows = [x for x in c.values() if isinstance(x, dict)]
        elif isinstance(c, list):
            rows = [x for x in c if isinstance(x, dict)]
        rows = sorted(rows, key=lambda r: r.get("id", ""))

        def num(r, k):
            v = r.get(k)
            return v if isinstance(v, (int, float)) else 0

        tot = {
            "rows": len(rows),
            "passed": sum(1 for r in rows if r.get("pass")),
            "inference_calls": sum(num(r, "inference_calls") for r in rows),
            "failed_tool_calls": sum(num(r, "failed_tool_calls") for r in rows),
            "off_path_calls": sum(num(r, "off_path_calls") for r in rows),
            "gated_out_calls": sum(num(r, "gated_out_calls") for r in rows),
            "loop_corrections": sum(num(r, "loop_corrections") for r in rows),
            "provider_errors": sum(num(r, "provider_errors") for r in rows),
            "tokens_in": sum(num(r, "tokens_in") for r in rows),
            "tokens_out": sum(num(r, "tokens_out") for r in rows),
            "first_tool_correct": sum(1 for r in rows if r.get("first_tool_correct")),
            "attempts": sum(num(r, "attempts") for r in rows),
            "wall_s": sum(walls.get(cond, {}).values()),
        }
        per_task = [
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "pass": bool(r.get("pass")),
                "calls": r.get("inference_calls"),
                "failed": r.get("failed_tool_calls"),
                "off_path": r.get("off_path_calls"),
                "gated_out": r.get("gated_out_calls"),
                "loops": r.get("loop_corrections"),
                "first_tool_correct": r.get("first_tool_correct"),
                "guidance_examples": r.get("guidance_examples"),
                "key_tools_present": r.get("key_tools_present"),
                "tokens_in": r.get("tokens_in"),
                "tokens_out": r.get("tokens_out"),
                "wall_s": walls.get(cond, {}).get(r.get("id")),
                "error": (r.get("error") or "")[:80],
            }
            for r in rows
        ]
        out[cond] = {"totals": tot, "per_task": per_task}
    json.dump(out, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
