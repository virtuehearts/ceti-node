#!/usr/bin/env python3
"""Live capability demo: ADB absent -> detected -> installed -> verified.

Runs one mission through the real CETI code runtime in this
sandbox, where `adb` is deliberately absent from the host PATH:

1. The planner's deterministic prerequisite pass builds the setup
   chain (host detection, ensure ADB, tablet detection, audit)
   even though the scripted model's plan omits all of it.
2. The ensure-ADB step downloads Android platform-tools 37.0.4
   from Google's pinned URL, verifies size + SHA-256, extracts it
   into the job tool directory, and probes `adb version`.
3. Tablet detection runs the installed `adb devices -l` (empty
   list: no tablet attached to this sandbox).
4. The model writes artifacts/adb-report.md from the real
   diagnose output; independent verification checks
   capability:adb, the report content, and the full REGULA
   receipt chain before the job may call itself complete.

The provider is scripted (no model tokens spent); its usage is
reported honestly as scripted-provider tokens. The ADB download
is a plain HTTPS fetch of a pinned, checksum-verified archive.

Usage: python3 scripts/demo_capability_mission.py [--root DIR]
"""
import argparse
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import capabilities, policy, receipts
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store


def tool_call(name, args, cid="c1"):
    return {"content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


SCAFFOLD_WRITES = {
    "Identify tablet board and drivers": (
        "artifacts/board-identification.md",
        "# Board identification\n\nNo tablet is attached to this "
        "host, so no board facts could be verified. Connect the "
        "tablet by USB with USB debugging enabled and re-run.\n"),
    "Research Linux-sunxi and U-Boot compatibility": (
        "artifacts/sunxi-research.md",
        "# sunxi / U-Boot research\n\nResearch is gated on board "
        "identification, which needs the physical tablet.\n"),
    "Build kernel and root filesystem": (
        "artifacts/kernel-build.md",
        "# Kernel build\n\nBlocked: board identification requires "
        "the physical tablet. Toolchain capabilities are detected "
        "by the prerequisite steps.\n"),
    "Produce Alpine microSD image plan": (
        "artifacts/alpine-image.md",
        "# Alpine image plan\n\nBlocked on board identification. "
        "No media will be written without explicit operator "
        "authorization and a verified recovery path.\n"),
}


class ScriptedProvider:
    """Deterministic stand-in for a model provider.

    The planning reply deliberately omits every setup step (one
    task: write the report) to prove the prerequisite pass. Run
    turns call the real tools: diagnose first, then write the
    report from the actual diagnose output.
    """

    def __init__(self):
        self.state = {}

    def __call__(self, request):
        if "tools" not in request:
            plan = {"tasks": [{
                "id": "task-1",
                "title": "write the adb report",
                "depends_on": [],
                "acceptance_criteria": []}]}
            return {"message": {"content": json.dumps(plan)},
                    "usage": {"prompt_tokens": 120,
                              "completion_tokens": 40,
                              "total_tokens": 160},
                    "provider": "scripted", "model": "scripted-1",
                    "routing_reason": "demo scripted provider"}
        text = json.dumps(request.get("messages"))
        usage = {"prompt_tokens": 200, "completion_tokens": 30,
                 "total_tokens": 230}
        for title, (path, content) in SCAFFOLD_WRITES.items():
            if ("task=%s" % title) in text and not self.state.get(title):
                self.state[title] = True
                return {"message": tool_call(
                    "write_file", {"path": path, "content": content}),
                    "usage": usage, "provider": "scripted",
                    "model": "scripted-1"}
        if "task=write the adb report" in text:
            if not self.state.get("diagnosed"):
                self.state["diagnosed"] = True
                return {"message": tool_call(
                    "diagnose", {"check": "adb_devices"}),
                    "usage": usage, "provider": "scripted",
                    "model": "scripted-1"}
            if not self.state.get("reported"):
                self.state["reported"] = True
                devices = ""
                for message in request.get("messages") or []:
                    if message.get("role") == "tool":
                        try:
                            result = json.loads(message.get("content")
                                                or "{}")
                        except ValueError:
                            continue
                        if result.get("check") == "adb_devices":
                            devices = result.get("stdout") or ""
                content = (
                    "# ADB report\n\n"
                    "Android Debug Bridge was installed into the job "
                    "tool directory by the harness (pinned download, "
                    "SHA-256 verified) and used to list attached "
                    "devices.\n\n"
                    "## adb devices -l\n\n```\n%s```\n\n"
                    "No tablet is attached to this host; the empty "
                    "device list is the recorded outcome. Connect "
                    "the tablet by USB with USB debugging enabled "
                    "to continue the hardware audit.\n" % devices)
                return {"message": tool_call(
                    "write_file",
                    {"path": "artifacts/adb-report.md",
                     "content": content}, cid="c2"),
                    "usage": usage, "provider": "scripted",
                    "model": "scripted-1"}
        return {"message": {"content": "Task complete; evidence is "
                                       "in the workspace artifacts."},
                "usage": usage, "provider": "scripted",
                "model": "scripted-1"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        default=os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data", "demo-capability"))
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    if os.path.isdir(root):
        shutil.rmtree(root)
    os.makedirs(root)

    host_adb = shutil.which("adb")
    print("host adb on PATH: %s" % (host_adb or "ABSENT (by design)"))
    if host_adb:
        print("WARNING: adb exists on this host; the demo will "
              "detect it as present instead of installing.")

    store = Store(os.path.join(root, "autonomy"))
    data_dir = os.path.join(root, "regula-data")
    runtime = Runtime(store, data_dir=data_dir,
                      provider=ScriptedProvider())
    profile = policy.CapabilityProfile(
        allow_host_diagnostics=True, allow_workspace_install=True,
        allow_network=True)
    goal = ("Detect the host and GPU, make sure Android Debug "
            "Bridge is available, list attached devices, and "
            "write artifacts/adb-report.md")
    criteria = ["capability:adb",
                "file:artifacts/adb-report.md",
                "contains:artifacts/adb-report.md:Android Debug Bridge",
                "receipt"]
    job_id = runtime.create_job(goal, criteria=criteria,
                                profile=profile)
    print("job:", job_id)
    print("\n--- task graph (prerequisite pass + model plan) ---")
    for task in store.list_tasks(job_id):
        print("  [%s] %s" % (task.get("kind") or "model",
                             task["title"]))
    job = runtime.run_job(job_id)
    print("\n--- result ---")
    print("status:", job["status"])
    if job.get("error"):
        print("error:", job["error"])
    print("\n--- tasks ---")
    for task in store.list_tasks(job_id):
        print("  %-18s %-55s %s" % (task.get("kind") or "model",
                                    task["title"][:55],
                                    task["status"]))
    print("\n--- capability installs ---")
    for record in store.list_capability_installs(job_id):
        print("  %s scope=%s status=%s version=%s" % (
            record["capability"], record["scope"], record["status"],
            record["version"]))
        print("    source: %s" % record["source_url"])
        print("    sha256: %s" % record["sha256"])
        print("    path:   %s" % record["path"])
    print("\n--- receipts ---")
    summary = receipts.verify_all(store, data_dir, job_id=job_id)
    print("  %d/%d receipts verified against the regula ledger" % (
        summary["verified"], summary["total"]))
    for receipt in store.list_receipts(job_id):
        payload = json.loads(receipt["payload_json"])
        print("  %s tool=%s exit=%s ledger=%s..." % (
            receipt["id"][:8], payload.get("tool"),
            payload.get("exit_status"),
            (receipt.get("ledger_event_hash") or "")[:16]))
    metrics = store.metrics(job_id)
    print("\n--- usage (scripted provider; no model tokens spent) ---")
    print("  provider calls: %s" % job.get("calls"))
    print("  total tokens:   %s" % metrics.get("total_tokens"))
    print("  cost:           %s (scripted provider; no billing)"
          % metrics.get("cost"))
    report_path = os.path.join(job["workspace"],
                               "artifacts/adb-report.md")
    print("\n--- artifacts/adb-report.md ---")
    if os.path.isfile(report_path):
        print(open(report_path, encoding="utf-8").read())
    else:
        print("(missing)")
    print("workspace:", job["workspace"])
    store.close()
    return 0 if job["status"] == "verified_complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
