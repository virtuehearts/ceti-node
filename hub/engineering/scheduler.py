"""Recurring mission scheduler.

Schedules are durable rows in the autonomy store. ``tick()`` is
the whole mechanism: it finds due schedules, creates a job for
each through the runtime factory, and advances next_run_at.
Missed intervals collapse into a single run (no catch-up storm).
The console bridge runs ``tick`` on a lazy daemon thread;
tests and the CLI call it directly. Scheduling never spends
inference tokens by itself — a job only starts when due.
"""
import time


def tick(store, runtime_factory, now=None):
    """Create jobs for every due schedule. Returns created job ids."""
    now = time.time() if now is None else float(now)
    created = []
    for schedule in store.due_schedules(now=now):
        runtime = runtime_factory()
        job_id = runtime.create_job(
            schedule["goal"], criteria=schedule.get("criteria") or [])
        store.mark_schedule_run(schedule["id"], job_id, now=now)
        store.add_event(job_id, "schedule_run",
                        "created by schedule %s" % schedule["id"],
                        data={"schedule_id": schedule["id"],
                              "interval_s": schedule["interval_s"]})
        created.append(job_id)
    return created


def run_due(store, runtime_factory, now=None):
    """Tick, then run each created job to completion (worker path)."""
    results = []
    for job_id in tick(store, runtime_factory, now=now):
        runtime = runtime_factory()
        job = runtime.run_job(job_id)
        results.append({"job_id": job_id,
                        "status": (job or {}).get("status") or ""})
    return results
