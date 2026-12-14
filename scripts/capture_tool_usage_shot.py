#!/usr/bin/env python3
"""Screenshot driver: t08 tool-usage mission mid-execution in
the CETI code console (Hub + local 3B), laptop 1440x900.

Starts its own 3B llama-server (port 11460) and Hub instance
(port 8891, throwaway data dir), runs the t08 fix-one-defect
mission through the real runtime into the Hub's store, and
captures the console while tool events are flowing, plus a
final-state shot. Stops everything it started.

Run with the preview venv python (Playwright):
  ~/workspace/venvs/preview/bin/python \
      scripts/capture_tool_usage_shot.py
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "benchmarks", "tool-usage"))

import run_tool_usage as suite  # noqa: E402
import tasks as suite_tasks  # noqa: E402

DATA = "/tmp/ceti-shot-data"
AUTONOMY = os.path.join(DATA, "autonomy")
MODEL = os.path.expanduser(
    "~/workspace/models/gguf/Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf")
PORT = 11460
HUB_PORT = 8891
OUT = os.path.join(REPO, "docs", "engineering", "screenshots")
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")


def log(*a):
    print("[shot]", *a, flush=True)


def main():
    from hub.engineering import policy as _policy
    from hub.engineering import router as _router
    from hub.engineering import runtime as _runtime
    from hub.engineering import store as _store

    subprocess.run(["rm", "-rf", DATA], check=False)
    os.makedirs(AUTONOMY, exist_ok=True)
    suite._raise_transport_timeouts()

    server = suite.LocalServer(
        MODEL, PORT, ctx=8192,
        log_path=os.path.join(DATA, "llama-server.log"))
    hub_proc = None
    try:
        server.start()
        log("3B server up:", server.model_id)
        profiles = [_router.ProviderProfile(
            "tool-usage-local",
            "http://127.0.0.1:%d/v1" % PORT, server.model_id,
            kind="local_llama", external=False,
            allow_private_data=True, priority=0,
            context_limit=8192, role="worker")]

        task = next(t for t in suite_tasks.TASKS
                    if t["id"] == "t08")
        project = os.path.join(DATA, "project-t08")
        os.makedirs(project, exist_ok=True)
        task["setup"](project)

        store = _store.Store(AUTONOMY)
        router = _router.Router(profiles=profiles, store=store)
        cap = _policy.CapabilityProfile(allow_escalation=False)
        rt = _runtime.Runtime(
            store, data_dir=os.path.join(AUTONOMY, "regula-data"),
            provider=router, profile=cap)
        job_id = rt.create_job(
            task["objective"], project_path=project,
            criteria=list(task["criteria"]),
            budgets=dict(suite.BUDGETS),
            disclosure_policy="local_only", profile=cap,
            plan_with_provider=True)
        job = store.get_job(job_id)
        if task.get("post_setup"):
            task["post_setup"](job["workspace"])
        log("job created:", job_id, "workspace:", job["workspace"])

        env = dict(os.environ)
        env["HUB_DATA_DIR"] = DATA
        env["HUB_CHAT_PORT"] = str(PORT)
        hub_log = open(os.path.join(DATA, "hub.log"), "wb")
        hub_proc = subprocess.Popen(
            [sys.executable, "-m", "hub", "web",
             "--port", str(HUB_PORT)],
            cwd=REPO, env=env, stdout=hub_log,
            stderr=subprocess.STDOUT, start_new_session=True)
        log("hub pid:", hub_proc.pid)
        for _ in range(60):
            try:
                import urllib.request
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/" % HUB_PORT,
                        timeout=3) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(2)
        else:
            raise SystemExit("hub did not come up")

        outcome = {}

        def run():
            try:
                outcome["job"] = rt.run_job(job_id)
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = "%s: %s" % (
                    type(exc).__name__, exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        log("mission running")

        # Wait until tool events are flowing and job still runs.
        # Turns on this box take 15-25 min (cold prompt eval at
        # ~2.5 tok/s), so the mid-run window needs an hour.
        deadline = time.time() + 3600
        midrun_ready = False
        while time.time() < deadline:
            journal = store.journal_list(job_id)
            finished = [r for r in journal
                        if r.get("status") == "finished"]
            job = store.get_job(job_id) or {}
            status = job.get("status")
            log("journal=%d finished=%d status=%s"
                % (len(journal), len(finished), status))
            if len(finished) >= 3 and status == "running":
                midrun_ready = True
                break
            if status in ("verified_complete", "reported",
                          "failed", "budget_exhausted",
                          "cancelled", "paused",
                          "waiting_approval"):
                log("job reached terminal-ish state:", status)
                break
            time.sleep(20)
        log("midrun_ready:", midrun_ready)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=CHROME, args=["--no-sandbox"])
            page = browser.new_page(
                viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror",
                    lambda e: errors.append(str(e)))

            def open_mission():
                page.goto("http://127.0.0.1:%d/" % HUB_PORT,
                          wait_until="networkidle",
                          timeout=60000)
                page.wait_for_timeout(2500)
                tab = page.locator(
                    '.view-tabs [data-tab="console"]').first
                if tab.count():
                    tab.click(timeout=5000)
                    page.wait_for_timeout(2000)
                mission = page.locator(
                    "#engJobs button.eng-job-btn").first
                if mission.count():
                    mission.click(timeout=5000)
                else:
                    page.fill("#engJobId", job_id)
                    page.get_by_role(
                        "button", name="LOAD JOB").click(
                            timeout=5000)
                # Wait until the job detail actually renders tool
                # events; a bare click can land before the queue
                # list refreshes and leave an empty console.
                page.wait_for_function(
                    "() => { const t = document.getElementById("
                    "'engTools'); return t && !t.textContent"
                    ".includes('No tool calls yet'); }",
                    timeout=60000)
                page.wait_for_timeout(3500)
                page.evaluate(
                    "document.getElementById('engTasks')"
                    "?.scrollIntoView({block:'start'})")
                page.wait_for_timeout(1500)

            open_mission()
            path = os.path.join(OUT, "11-tool-usage-midrun.png")
            page.screenshot(path=path)
            log("wrote", path, os.path.getsize(path))

            # Final state once the mission settles.
            thread.join(timeout=3600)
            job = store.get_job(job_id) or {}
            log("final status:", job.get("status"),
                "error:", outcome.get("error"))
            open_mission()
            path = os.path.join(OUT, "12-tool-usage-final.png")
            page.screenshot(path=path)
            log("wrote", path, os.path.getsize(path))
            log("page errors:", errors)
            browser.close()

        journal = store.journal_list(job_id)
        summary = {
            "job_id": job_id,
            "status": (store.get_job(job_id) or {}).get("status"),
            "tool_sequence": [r.get("tool") for r in journal],
            "midrun_ready": midrun_ready,
            "error": outcome.get("error"),
        }
        with open(os.path.join(DATA, "shot-summary.json"),
                  "w") as f:
            json.dump(summary, f, indent=2)
        log(json.dumps(summary))
    finally:
        if hub_proc is not None and hub_proc.poll() is None:
            try:
                os.killpg(os.getpgid(hub_proc.pid),
                          signal.SIGTERM)
                hub_proc.wait(timeout=15)
            except Exception:
                try:
                    os.killpg(os.getpgid(hub_proc.pid),
                              signal.SIGKILL)
                except Exception:
                    pass
            log("hub stopped")
        server.stop()
        log("3B server stopped")


if __name__ == "__main__":
    main()
