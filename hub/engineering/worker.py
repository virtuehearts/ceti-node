"""Job execution / lease loop for the CETI code console."""
import time

from .runtime import Runtime


class Worker:
    """Polls queued jobs, recovers crashed work, runs jobs under leases.

    Heartbeats happen inside the runtime at step boundaries and
    never spend a model call.
    """

    def __init__(self, store, data_dir="", provider=None, profile=None):
        self.store = store
        self.runtime = Runtime(store, data_dir=data_dir,
                               provider=provider, profile=profile)

    def recover(self):
        return self.store.recover()

    def run_once(self, job_id=None):
        self.recover()
        if job_id:
            return self.runtime.run_job(job_id)
        for job in self.store.list_jobs(limit=50):
            if job["status"] in ("queued", "interrupted", "waiting_approval"):
                return self.runtime.run_job(job["id"])
        return None

    def run_loop(self, max_jobs=10, poll_s=2.0):
        done = []
        for _ in range(max_jobs):
            job = self.run_once()
            if job is None:
                break
            done.append(job["id"])
            if job["status"] in ("queued", "running"):
                time.sleep(poll_s)
        return done
