"""CETI code console bridge: kit reference behaviour plus Phase A
extensions (leases, pause/cancel/steer, events, approvals,
artifacts, verify, telemetry). Providers/processes mocked; no
network, no spend.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from hub.console_bridge import ConsoleBridge, Profile  # noqa: E402


class FakeStore:
    """Minimal engineering-store stand-in exercising the bridge's
    store adapter paths (tasks, approvals, artifacts, receipts)."""

    def __init__(self, root):
        self.root = Path(root)
        self.jobs = {}
        self.approvals = []
        self.artifacts = []
        self.decided = []
        self.leases = {}

    def get_job(self, jid):
        return self.jobs.get(jid)

    def update_job(self, jid, fields):
        self.jobs.setdefault(jid, {"id": jid}).update(fields)
        return True

    def list_tasks(self, jid):
        return [{"id": "t1", "title": "inspect", "status": "done"}]

    def list_approvals(self, jid=None):
        return [a for a in self.approvals
                if jid is None or a.get("job_id") == jid]

    def decide_approval(self, aid, decision):
        self.decided.append((aid, decision))
        for entry in self.approvals:
            if entry["id"] == aid:
                entry["status"] = decision
                return dict(entry)
        raise FileNotFoundError("unknown approval")

    def list_artifacts(self, jid):
        return list(self.artifacts)

    def artifact_path(self, jid, aid):
        for entry in self.artifacts:
            if entry["id"] == aid:
                return entry["_path"]
        return None

    def artifact_dir(self, jid):
        return str(self.root / jid)

    def verify_receipts(self, jid):
        return {"ok": True, "count": 3, "error": ""}

    def receipt_summary(self, jid):
        return {"count": 3, "ok": True, "error": ""}

    def get_lease(self, jid):
        return self.leases.get(jid)


# Captured before any test patches subprocess.Popen: the fake
# factory delegates non-worker spawns (sandbox probes) to it.
_REAL_POPEN = subprocess.Popen


class FakeProc:
    """Stateful stand-in for a worker subprocess.

    poll() returns the current return code; terminate()/kill()
    flip it, so tests survive any number of liveness polls (the
    queue dispatch polls workers on every bridge call).
    """

    def __init__(self, pid=424242, rc=None):
        self.pid = pid
        self._rc = rc
        self.terminate_calls = 0

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminate_calls += 1
        if self._rc is None:
            self._rc = -15

    def kill(self):
        if self._rc is None:
            self._rc = -9

    def wait(self, timeout=None):
        return self._rc


def fake_popen_factory(procs, rc=None, calls=None, fail=False):
    """Popen side_effect: fake only worker launches.

    The executor's sandbox probes also spawn processes through
    subprocess.Popen (patched module-wide here); those delegate
    to the real Popen so probe results stay truthful. Worker
    commands end in ("worker"|"resume", job_id). ``rc`` is the
    fake worker's initial exit code (None = still running);
    ``calls`` records worker launch (args, kwargs); ``fail``
    raises OSError on worker launch only.
    """
    def factory(*args, **kwargs):
        argv = list(args[0]) if args else []
        if len(argv) >= 2 and argv[-2] in ("worker", "resume"):
            if fail:
                raise OSError("no python")
            proc = FakeProc(pid=424242 + len(procs), rc=rc)
            procs.append(proc)
            if calls is not None:
                calls.append((args, kwargs))
            return proc
        return _REAL_POPEN(*args, **kwargs)
    return factory


class ConsoleBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "jobs"
        self.bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock")},
            self.tmp.name)

    # ---- kit reference behaviour -------------------------------------

    @patch("hub.console_bridge.subprocess.Popen")
    def test_start(self, popen):
        procs, calls = [], []
        popen.side_effect = fake_popen_factory(procs, calls=calls)
        j = self.bridge.start("audit", "local", clarify=False)
        self.assertTrue(j["worker_active"])
        self.assertEqual(j["status"], "queued")
        args, kwargs = calls[-1]
        self.assertFalse(kwargs["shell"])
        self.assertNotIn("key_env", j)
        argv = args[0]
        self.assertEqual(argv[1:4], ["-m", "hub.autonomy", "--root"])
        # worker when the core store is present, resume otherwise
        self.assertIn(argv[-2], ("resume", "worker"))
        self.assertEqual(kwargs["cwd"], self.tmp.name)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

    def test_provider_test_unknown_is_operator_error(self):
        # E2E finding: testing an unknown provider surfaced as
        # "internal error" (uncaught KeyError). It must be a
        # clean operator error.
        with self.assertRaises(ValueError) as ctx:
            self.bridge.provider_test("local")
        self.assertIn("no provider named", str(ctx.exception))
        with self.assertRaises(ValueError):
            self.bridge.provider_priority("local", 5)

    @patch("hub.console_bridge.subprocess.Popen")
    def test_allow_install_profile_reaches_runtime(self, popen):
        # E2E finding: the bridge Profile had no allow_install
        # field and _create_via_runtime never mapped it, so
        # agent-initiated host installs could never park for
        # approval through the console — the deterministic
        # ensure step failed the job outright.
        popen.side_effect = fake_popen_factory([])
        bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock",
                              allow_install=True)},
            self.tmp.name)
        j = bridge.start("audit", "local", clarify=False)
        job = bridge._store.get_job(j["id"])
        self.assertTrue(
            (job["config"]["profile"] or {}).get("allow_install"))
        # Default stays off (fail closed).
        j2 = self.bridge.start("audit", "local", clarify=False)
        job2 = self.bridge._store.get_job(j2["id"])
        self.assertFalse(
            (job2["config"]["profile"] or {}).get("allow_install"))

    @patch("hub.console_bridge.subprocess.Popen")
    def test_create_fallback_preserves_operator_profile(self, popen):
        # E2E finding: when the runtime create raised, _create_job
        # silently fell back to a compatibility path whose config
        # carried no capability profile — the job ran with an
        # all-False default ceiling (allow_install lost) and no
        # record of the failure. The fallback must preserve the
        # operator profile/budgets and note the failure in events.
        popen.side_effect = fake_popen_factory([])
        bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock",
                              allow_install=True)},
            self.tmp.name)
        bridge._runtime.create_job = Mock(
            side_effect=OSError("workspace prep failed"))
        j = bridge.start("audit", "local", clarify=False)
        job = bridge._store.get_job(j["id"])
        self.assertTrue(
            (job["config"]["profile"] or {}).get("allow_install"))
        self.assertEqual(job["config"]["disclosure_policy"],
                         "local_only")
        events = bridge._store.list_events(j["id"])
        self.assertTrue(any(
            e["kind"] == "create_fallback" for e in events))

    @patch("hub.console_bridge.subprocess.Popen")
    def test_verify_compute_does_not_block_bridge(self, popen):
        # E2E mutex convoy: verify held the bridge mutex through
        # whole-ledger re-hashing, so every poll queued behind
        # it. Verify compute now runs outside the mutex; status
        # must answer while a slow verify is in flight.
        import threading
        popen.side_effect = fake_popen_factory([])
        j = self.bridge.start("audit", "local", clarify=False)
        entered = threading.Event()
        release = threading.Event()

        def slow_verify(path):
            entered.set()
            release.wait(10)
            return (True, 1, "")

        with patch("hub.regula.verify", side_effect=slow_verify):
            worker = threading.Thread(
                target=self.bridge.verify, args=(j["id"],),
                daemon=True)
            worker.start()
            self.assertTrue(entered.wait(10))
            started = time.time()
            status = self.bridge.status(j["id"])
            elapsed = time.time() - started
            release.set()
            worker.join(10)
        self.assertEqual(status["id"], j["id"])
        self.assertLess(elapsed, 2.0)

    def test_capabilities_detection_cached(self):
        # Capability detection shells out per tool; polls must
        # reuse the TTL cache, and invalidation re-detects.
        calls = []

        def fake_detect(workspace=None, path_dirs=()):
            calls.append(1)
            return [{"name": "python", "present": True,
                     "path": "/usr/bin/python3", "version": "3.12",
                     "source": "host", "detail": ""}]

        with patch("hub.engineering.capabilities.detect_all",
                   side_effect=fake_detect):
            first = self.bridge.capabilities()
            second = self.bridge.capabilities()
            self.assertEqual(len(calls), 1)
            self.assertEqual(first["capabilities"][0]["name"],
                             "python")
            self.assertEqual(second["capabilities"][0]["present"],
                             True)
            self.bridge._invalidate_capability_cache()
            self.bridge.capabilities()
            self.assertEqual(len(calls), 2)

    @patch("hub.console_bridge.subprocess.Popen")
    def test_dispatch_tick_launches_queued_headless(self, popen):
        # E2E friction: dispatch was opportunistic on bridge
        # activity, so an API-only operator's queued job waited
        # for the next API call. The tick must launch it with
        # no bridge call in between, and never double-launch.
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock")},
            self.tmp.name, dispatch_tick_s=0.05)
        self.addCleanup(bridge.stop_dispatch_thread)
        first = bridge.start("first mission", "local",
                             clarify=False)
        second = bridge.start("second mission", "local",
                              clarify=False)
        self.assertEqual(len(procs), 1)  # slot busy; second queued
        self.assertFalse(second["worker_active"])
        # First worker finishes; no bridge call happens after
        # this point — only the tick may launch the second job.
        procs[0]._rc = 0
        deadline = time.time() + 5
        while len(procs) < 2 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(procs), 2)
        # Settle: further ticks must not double-launch.
        time.sleep(0.3)
        self.assertEqual(len(procs), 2)
        self.assertTrue(bridge.status(second["id"])["worker_active"])
        self.assertNotEqual(first["id"], second["id"])

    def test_telemetry_host_probes_cached(self):
        # Host probes (GPU/inference/isolation/memory) are
        # TTL-cached: two polls, one probe each.
        gpu = Mock(return_value={"available": False})
        memory = Mock(return_value={"available": True})
        inference = Mock(return_value={"available": True})
        isolation = Mock(return_value={"label": "x", "probe": None})
        with patch.object(self.bridge, "_gpu_telemetry", gpu), \
                patch.object(self.bridge, "_memory_telemetry",
                             memory), \
                patch.object(self.bridge, "_inference_telemetry",
                             inference), \
                patch.object(self.bridge, "_isolation_telemetry",
                             isolation):
            self.bridge.telemetry()
            self.bridge.telemetry()
        for mock in (gpu, memory, inference, isolation):
            self.assertEqual(mock.call_count, 1)

    @patch("hub.console_bridge.subprocess.Popen")
    def test_start_defers_workspace_prep_to_worker(self, popen):
        # E2E friction: submit blocked on workspace prep. The
        # bridge must create with defer_prep so the POST returns
        # with the job queued; prep happens in the worker.
        popen.side_effect = fake_popen_factory([])
        real_create = self.bridge._runtime.create_job
        seen = {}

        def recording_create(goal, **kwargs):
            seen.update(kwargs)
            return real_create(goal, **kwargs)

        self.bridge._runtime.create_job = recording_create
        j = self.bridge.start("audit", "local", clarify=False)
        self.assertTrue(seen.get("defer_prep"))
        job = self.bridge._store.get_job(j["id"])
        self.assertTrue(job["config"]["prep_pending"])
        self.assertEqual(self.bridge._store.list_tasks(j["id"]), [])

    def test_unknown_budget_field_rejected(self):
        # A typo'd budget dimension must fail loudly, not
        # silently do nothing.
        with self.assertRaises(ValueError) as ctx:
            self.bridge.start("audit", "local", clarify=False,
                              budgets={"max_call": 5})
        self.assertIn("max_call", str(ctx.exception))

    def test_unknown_profile(self):
        with self.assertRaises(ValueError):
            self.bridge.start("audit", "https://unknown")

    def test_invalid_id(self):
        with self.assertRaises(ValueError):
            self.bridge.status("../secret")
        with self.assertRaises(FileNotFoundError):
            self.bridge.status("a" * 32)

    @patch("hub.console_bridge.subprocess.Popen")
    def test_worker_exit(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        self.assertEqual(j["status"], "worker_exited")
        self.assertFalse(j["worker_active"])

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_second_start_queues_then_dispatches(self, popen, _killpg):
        # The console is a jobs queue: a second mission submitted
        # while a worker runs is queued (submit-and-forget), not
        # rejected, and dispatches when the worker slot frees.
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        first = self.bridge.start("audit", "local", clarify=False)
        self.assertTrue(first["worker_active"])
        second = self.bridge.start("second", "local", clarify=False)
        self.assertEqual(second["status"], "queued")
        self.assertFalse(second["worker_active"])
        self.assertEqual(second["queue_position"], 1)
        self.assertFalse(second["launch_error"])
        self.assertEqual(len(procs), 1)
        jobs = self.bridge.list_jobs()
        self.assertEqual([j["queue_group"] for j in jobs],
                         ["running", "queued"])
        # The first worker exits; the next bridge call dispatches
        # the queued job into the freed slot.
        procs[0]._rc = 0
        jobs = self.bridge.list_jobs()
        self.assertEqual(len(procs), 2)
        by_id = {j["id"]: j for j in jobs}
        self.assertTrue(by_id[second["id"]]["worker_active"])
        self.assertIsNone(by_id[second["id"]]["queue_position"])

    @patch("hub.console_bridge.subprocess.Popen")
    def test_jobs_list_payload_slim_detail_on_status(self, popen):
        # The queue rows render id/status/group/position/goal/
        # launch_error (+ worker_active); model/calls/usage/
        # timestamps belong to the per-job status endpoint and
        # must not ride every list poll.
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit the parser", "local",
                              clarify=False)
        entries = self.bridge.list_jobs()
        self.assertEqual(len(entries), 1)
        self.assertEqual(
            set(entries[0].keys()),
            {"id", "status", "worker_active", "queue_group",
             "queue_position", "goal", "launch_error"})
        self.assertEqual(entries[0]["goal"], "audit the parser")
        detail = self.bridge.status(j["id"])
        for key in ("model", "provider", "profile", "calls",
                    "max_calls", "usage", "created_at",
                    "updated_at"):
            self.assertIn(key, detail)

    # ---- launch failure / leases ---------------------------------------

    @patch("hub.console_bridge.subprocess.Popen")
    def test_launch_failure_leaves_queued_with_error(self, popen):
        popen.side_effect = fake_popen_factory([], fail=True)
        j = self.bridge.start("audit", "local", clarify=False)
        self.assertEqual(j["status"], "queued")
        self.assertFalse(j["worker_active"])
        self.assertIn("launch failed", j["launch_error"])

    def _set_status(self, jid, status, **fields):
        store = self.bridge._store
        if store is not None and hasattr(store, "set_status"):
            store.set_status(jid, status)
            if fields:
                store.update_job(jid, **fields)
            return
        job_file = self.root / jid / "job.json"
        job = json.loads(job_file.read_text(encoding="utf-8"))
        job["status"] = status
        job.update(fields)
        job_file.write_text(json.dumps(job), encoding="utf-8")

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_stale_lock_reconciled_on_resume(self, popen, _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        j = self.bridge.start("audit", "local", clarify=False)
        jid = j["id"]
        procs[0]._rc = 1  # worker died
        # Simulate a crashed worker: status running, lock with dead pid.
        self._set_status(jid, "running")
        (self.root / jid / "run.lock").write_text(
            "4194303", encoding="utf-8")
        self.assertEqual(self.bridge.status(jid)["status"], "worker_exited")
        resumed = self.bridge.resume(jid)
        self.assertTrue(resumed["worker_active"])
        self.assertFalse((self.root / jid / "run.lock").exists())

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_fresh_lease_of_dead_worker_does_not_block_resume(
            self, popen, _killpg):
        # E2E finding: after a worker kill, resume was refused
        # with "live lease" for the full lease TTL even though
        # the bridge's tracked worker was provably dead. A fresh
        # lease from a dead tracked worker must clear.
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        j = self.bridge.start("audit", "local", clarify=False)
        jid = j["id"]
        procs[0]._rc = 1  # worker died (e.g. SIGKILL)
        self._set_status(jid, "running")
        store = self.bridge._store
        self.assertIsNotNone(store)
        self.assertTrue(store.acquire_lease(jid, "worker-dead",
                                            ttl_s=600))
        self.assertEqual(self.bridge.status(jid)["status"],
                         "worker_exited")
        resumed = self.bridge.resume(jid)
        self.assertTrue(resumed["worker_active"])

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_approval_decision_relaunches_parked_job(
            self, popen, _killpg):
        # E2E finding: approving (or denying) a parked job's
        # approval recorded the decision but never relaunched
        # the worker — the job sat in waiting_approval until a
        # manual Resume. Both decisions must move the job.
        for decision in ("approve", "deny"):
            procs = []
            popen.side_effect = fake_popen_factory(procs)
            j = self.bridge.start("audit", "local", clarify=False)
            jid = j["id"]
            procs[0]._rc = 1  # worker parked and exited
            self._set_status(jid, "waiting_approval")
            store = self.bridge._store
            approval = store.create_approval(
                jid, "digest-" + decision, tool="run_console",
                category="network", target="wget http://x")
            self.assertEqual(self.bridge.status(jid)["status"],
                             "waiting_approval")
            self.bridge.decide_approval(approval["id"], decision)
            after = self.bridge.status(jid)
            self.assertTrue(after["worker_active"],
                            "%s did not relaunch" % decision)
            procs[-1]._rc = 0  # let the relaunched worker finish

    @patch("hub.console_bridge.subprocess.Popen")
    def test_live_lock_blocks_resume(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        jid = j["id"]
        self._set_status(jid, "running")
        (self.root / jid / "run.lock").write_text(
            str(os.getpid()), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.bridge.resume(jid)

    # ---- control operations ---------------------------------------------

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_pause_then_resume(self, popen, _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        j = self.bridge.start("audit", "local", clarify=False)
        paused = self.bridge.pause(j["id"])
        self.assertEqual(paused["status"], "paused")
        self.assertGreaterEqual(procs[0].terminate_calls, 1)
        resumed = self.bridge.resume(j["id"])
        self.assertTrue(resumed["worker_active"])
        self.assertEqual(len(procs), 2)

    @patch("hub.console_bridge.os.killpg",
           side_effect=ProcessLookupError)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_cancel_sets_flag_and_terminates(self, popen, _killpg):
        procs = []
        popen.side_effect = fake_popen_factory(procs)
        j = self.bridge.start("audit", "local", clarify=False)
        cancelled = self.bridge.cancel(j["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertGreaterEqual(procs[0].terminate_calls, 1)
        self.assertTrue((self.root / j["id"] / "cancel.flag").exists())
        again = self.bridge.cancel(j["id"])
        self.assertEqual(again["status"], "cancelled")

    @patch("hub.console_bridge.subprocess.Popen")
    def test_cancel_terminal_job_conflicts(self, popen):
        popen.side_effect = fake_popen_factory([], rc=0)
        j = self.bridge.start("audit", "local", clarify=False)
        self._set_status(j["id"], "reported", report="done")
        with self.assertRaises(RuntimeError):
            self.bridge.cancel(j["id"])

    @patch("hub.console_bridge.subprocess.Popen")
    def test_steer_records_instruction(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        out = self.bridge.steer(j["id"], "check the partitions next")
        self.assertFalse(out["steer_queued"])
        events = self.bridge.events(j["id"], after_seq=0)
        tools = [e["tool"] for e in events["events"]]
        self.assertTrue(
            any("steer" in t for t in tools),
            "expected a steering event, got %r" % tools)
        store = self.bridge._store
        if store is not None and hasattr(store, "pop_steering"):
            self.assertEqual(store.pop_steering(j["id"]),
                             ["check the partitions next"])

    def test_steer_validation(self):
        with self.assertRaises(ValueError):
            self.bridge.steer("a" * 32, "  ")

    # ---- events -----------------------------------------------------------

    @patch("hub.console_bridge.subprocess.Popen")
    def test_events_after_seq_paging(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        store = self.bridge._store
        if store is not None and hasattr(store, "add_event"):
            for kind, detail in (("diagnose", "ok"),
                                 ("write_file", "wrote"),
                                 ("diagnose", "ok2")):
                store.add_event(j["id"], kind, detail)
        else:
            job_file = self.root / j["id"] / "job.json"
            job = json.loads(job_file.read_text(encoding="utf-8"))
            job["events"] = [
                {"time": 1.0, "tool": "diagnose", "result": "ok"},
                {"time": 2.0, "tool": "write_file", "result": "wrote"},
                {"time": 3.0, "tool": "diagnose", "result": "ok2"},
            ]
            job_file.write_text(json.dumps(job), encoding="utf-8")
        all_events = self.bridge.events(j["id"], after_seq=0,
                                        limit=500)["events"]
        seqs = [e["seq"] for e in all_events]
        self.assertGreaterEqual(len(seqs), 3)
        page = self.bridge.events(j["id"], after_seq=seqs[0], limit=1)
        self.assertEqual([e["seq"] for e in page["events"]], [seqs[1]])
        self.assertEqual(page["next_seq"], seqs[1])
        self.assertTrue(page["has_more"])
        rest = self.bridge.events(j["id"], after_seq=page["next_seq"])
        self.assertEqual(rest["events"][0]["seq"], seqs[2])
        with self.assertRaises(ValueError):
            self.bridge.events(j["id"], after_seq=-1)

    # ---- artifacts -----------------------------------------------------------

    @patch("hub.console_bridge.subprocess.Popen")
    def test_artifacts_and_traversal_denial(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        report = self.bridge._workspace_dir(j["id"]) / "artifacts" \
            / "out.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# findings\n", encoding="utf-8")
        artifacts = self.bridge.artifacts(j["id"])
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["name"], "out.md")
        path = self.bridge.artifact_path(j["id"], artifacts[0]["id"])
        self.assertEqual(path.read_text(encoding="utf-8"), "# findings\n")
        with self.assertRaises(ValueError):
            self.bridge.artifact_path(j["id"], "../job.json")
        with self.assertRaises(ValueError):
            self.bridge.artifact_path(j["id"], "..%2fjob.json")
        with self.assertRaises(FileNotFoundError):
            self.bridge.artifact_path(j["id"], "0" * 16)

    @patch("hub.console_bridge.subprocess.Popen")
    def test_workspace_file_save_read_and_confinement(self, popen):
        popen.side_effect = fake_popen_factory([])
        j = self.bridge.start("edit", "local", clarify=False)
        saved = self.bridge.save_workspace_file(
            j["id"], "notes/operator.md", "operator note\n")
        self.assertEqual(saved["size"], len("operator note\n"))
        loaded = self.bridge.workspace_file(j["id"], "notes/operator.md")
        self.assertEqual(loaded["content"], "operator note\n")
        status = self.bridge.status(j["id"])
        self.assertTrue(any(
            event.get("kind") == "operator_edit"
            for event in status.get("events") or []))
        with self.assertRaises(ValueError):
            self.bridge.save_workspace_file(j["id"], "../escape.txt", "x")
        with self.assertRaises(ValueError):
            self.bridge.save_workspace_file(
                j["id"], "big.txt", "x" * 262145)

    # ---- profiles / status hygiene -------------------------------------------

    def test_profiles_public_hides_secrets(self):
        os.environ["CETI_TEST_KEY"] = "sk-secret-value"
        self.addCleanup(os.environ.pop, "CETI_TEST_KEY", None)
        bridge = ConsoleBridge(
            self.root,
            {"cloud": Profile("https://api.example.test/v1", "m",
                              key_env="CETI_TEST_KEY",
                              provider="openrouter",
                              allow_external=True,
                              capabilities=("code", "tools"),
                              context_limit=32000)},
            self.tmp.name)
        public = bridge.profiles_public()
        self.assertEqual(len(public), 1)
        self.assertNotIn("key_env", public[0])
        self.assertNotIn("sk-secret-value", json.dumps(public))
        self.assertTrue(public[0]["key_configured"])
        self.assertEqual(public[0]["capabilities"], ["code", "tools"])

    def test_profile_rejects_credentialed_base(self):
        with self.assertRaises(ValueError):
            Profile("https://user:pass@example.test/v1", "m")
        with self.assertRaises(ValueError):
            Profile("http://example.test/v1", "m")

    @patch("hub.console_bridge.subprocess.Popen")
    def test_status_has_no_secrets_and_acceptance_criteria(self, popen):
        popen.side_effect = fake_popen_factory([])
        j = self.bridge.start(
            "audit", "local",
            acceptance_criteria=["report lists partitions", "no claims"])
        self.assertEqual(j["acceptance_criteria"], [
            {"type": "text_contains", "text": "report lists partitions"},
            {"type": "text_contains", "text": "no claims"},
        ])
        self.assertNotIn("key_env", json.dumps(j))
        store = self.bridge._store
        if store is not None and hasattr(store, "get_job"):
            raw = store.get_job(j["id"])
            self.assertEqual(raw["criteria"], [
                {"type": "text_contains", "text": "report lists partitions"},
                {"type": "text_contains", "text": "no claims"},
            ])
            self.assertNotIn("sk-", json.dumps(raw.get("config") or {}))
        else:
            job = json.loads((self.root / j["id"] / "job.json")
                             .read_text(encoding="utf-8"))
            self.assertIn("Acceptance criteria:", job["goal"])

    # ---- verify / telemetry -----------------------------------------------------

    @patch("hub.console_bridge.subprocess.Popen")
    def test_verify_empty_ledger_is_unknown(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        out = self.bridge.verify(j["id"])
        self.assertEqual(out["status"], "unknown")
        self.assertFalse(out["verified"])
        self.assertTrue(out["regula"]["ok"])
        self.assertEqual(out["regula"]["height"], 0)

    @patch("hub.console_bridge.subprocess.Popen")
    def test_verify_pays_one_chain_verification(self, popen):
        # verify_all verifies the chain for its snapshot; the
        # bridge must reuse that verdict for height instead of
        # calling regula.verify a second time.
        from hub import regula
        from hub.engineering import receipts as receipts_mod
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        regula_dir = str(self.root / "regula-data")
        os.makedirs(regula_dir, exist_ok=True)
        for key in ("k1", "k2"):
            receipts_mod.issue_receipt(
                self.bridge._store, regula_dir, j["id"], key,
                tool="write_file", step=1, provider="local",
                model="m", policy_decision={"allowed": True},
                exit_status="ok", artifact_hashes=["a" * 64])
        real_verify = regula.verify
        calls = []

        def counting(path):
            calls.append(path)
            return real_verify(path)

        with patch("hub.regula.verify", side_effect=counting):
            out = self.bridge.verify(j["id"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["status"], "verified")
        self.assertTrue(out["regula"]["ok"])
        _ok, expected_height, _err = real_verify(regula_dir)
        self.assertEqual(out["regula"]["height"], expected_height)
        self.assertEqual(out["receipts"]["verified"], 2)

    @patch("hub.console_bridge.shutil.which", return_value=None)
    @patch("hub.console_bridge.subprocess.Popen")
    def test_telemetry_unknown_gpu_and_cost(self, popen, _which):
        popen.side_effect = fake_popen_factory([])
        j = self.bridge.start("audit", "local", clarify=False)
        tele = self.bridge.telemetry(j["id"])
        self.assertFalse(tele["gpu"]["available"])
        self.assertIsNone(tele["gpu"]["util_pct"])
        self.assertIsNone(tele["gpu"]["vram_total_mb"])
        self.assertIsNone(tele["cost"]["amount"])
        self.assertFalse(tele["cost"]["priced"])
        self.assertEqual(tele["engine"]["route"], "LOCAL")
        self.assertIsNone(
            tele["context"]["tokens_per_verified_completion"])
        self.assertTrue(tele["heartbeat"]["worker_active"])

    @patch("hub.console_bridge.subprocess.Popen")
    def test_context_efficiency_from_job_telemetry(self, popen):
        popen.side_effect = fake_popen_factory([], rc=1)
        j = self.bridge.start("audit", "local", clarify=False)
        store = self.bridge._store
        if store is not None and hasattr(store, "record_usage"):
            store.record_usage(
                j["id"], provider="local", model="mock",
                prompt_tokens=800, completion_tokens=200,
                total_tokens=1000, context_tokens_est=8000,
                context_utilization=0.25, retrieved_bytes=4096,
                retrieved_files=5, compaction_count=2, cost=0.5)
            for task in store.list_tasks(j["id"]):
                store.update_task(task["id"],
                                  status="verified_complete")
            if not store.list_tasks(j["id"]):
                tid = store.create_task(j["id"], "only task")
                store.update_task(tid, status="verified_complete")
            tele = self.bridge.telemetry(j["id"])
            self.assertEqual(tele["context"]["used"], 8000)
            self.assertEqual(tele["context"]["util_pct"], 25.0)
            self.assertEqual(tele["context"]["retrieved_bytes"], 4096)
            self.assertEqual(tele["context"]["compactions"], 2)
            self.assertEqual(tele["cost"]["amount"], 0.5)
            verified = tele["context"]["verified_completions"]
            self.assertGreaterEqual(verified, 1)
            self.assertEqual(
                tele["context"]["tokens_per_verified_completion"],
                round(1000 / verified, 1))
        else:
            job_file = self.root / j["id"] / "job.json"
            job = json.loads(job_file.read_text(encoding="utf-8"))
            job["usage"] = {"total_tokens": 1000}
            job["telemetry"] = {
                "context_used": 8000, "context_limit": 32000,
                "retrieved_excerpts": 5, "retrieved_bytes": 4096,
                "compactions": 2, "verified_completions": 4,
            }
            job_file.write_text(json.dumps(job), encoding="utf-8")
            tele = self.bridge.telemetry(j["id"])
            self.assertEqual(tele["context"]["used"], 8000)
            self.assertEqual(tele["context"]["util_pct"], 25.0)
            self.assertEqual(tele["context"]["retrieved_excerpts"], 5)
            self.assertEqual(tele["context"]["compactions"], 2)
            self.assertEqual(
                tele["context"]["tokens_per_verified_completion"],
                250.0)

    # ---- store-backed paths -------------------------------------------------------

    @patch("hub.console_bridge.subprocess.Popen")
    def test_store_backed_status_approvals_artifacts_verify(self, popen):
        popen.side_effect = fake_popen_factory([])
        store = FakeStore(self.root)
        bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock")},
            self.tmp.name, store=store)
        j = bridge.start("audit", "local", clarify=False)
        jid = j["id"]
        store.jobs[jid].update({
            "status": "running", "model": "mock",
            "calls": 2, "max_calls": 12,
            "usage": {"total_tokens": 300},
        })
        store.approvals.append({
            "id": "appr1", "job_id": jid, "status": "pending",
            "action": "run build command: make all",
            "created_at": time.time(),
        })
        artifact_file = self.root / jid / "build.log"
        artifact_file.parent.mkdir(parents=True, exist_ok=True)
        artifact_file.write_text("build ok\n", encoding="utf-8")
        store.artifacts.append({
            "id": "art1", "name": "build.log", "size": 9,
            "_path": str(artifact_file),
        })
        status = bridge.status(jid)
        self.assertEqual(status["tasks"][0]["title"], "inspect")
        self.assertEqual(status["approvals_pending"], 1)
        self.assertEqual(status["receipts"]["count"], 3)
        decided = bridge.decide_approval("appr1", "approve")
        self.assertEqual(decided["status"], "approved")
        # Core decide APIs take a boolean; the bridge must not pass
        # a truthy string that would approve a denial.
        self.assertEqual(store.decided, [("appr1", True)])
        self.assertEqual(
            bridge.artifact_path(jid, "art1").read_text(
                encoding="utf-8"), "build ok\n")
        verified = bridge.verify(jid)
        self.assertEqual(verified["status"], "verified")
        self.assertTrue(verified["verified"])
        with self.assertRaises(ValueError):
            bridge.decide_approval("appr1", "maybe")

    def test_approvals_roundtrip(self):
        with patch("hub.console_bridge.subprocess.Popen") as popen:
            popen.side_effect = fake_popen_factory([], rc=1)
            j = self.bridge.start("audit", "local", clarify=False)
        store = self.bridge._store
        if store is not None and hasattr(store, "create_approval"):
            approval = store.create_approval(
                j["id"], "digest-1", tool="adb",
                category="host_privileged", target="flash device")
            aid = approval["id"]
        else:
            aid = "appr9"
            approvals_file = self.root / j["id"] / "approvals.json"
            approvals_file.write_text(json.dumps([{
                "id": aid, "status": "pending",
                "action": "flash device via adb",
            }]), encoding="utf-8")
        pending = self.bridge.approvals(j["id"])
        self.assertEqual(len(pending), 1)
        self.assertIn("flash device", pending[0]["action"])
        decided = self.bridge.decide_approval(aid, "deny",
                                              note="not yet")
        self.assertEqual(decided["status"], "denied")
        with self.assertRaises(RuntimeError):
            self.bridge.decide_approval(aid, "approve")
        with self.assertRaises(FileNotFoundError):
            self.bridge.decide_approval("nope1", "approve")

    def test_legacy_mode_without_core(self):
        # store=False + no autonomy module: pure kit-preview layout.
        bridge = ConsoleBridge(
            Path(self.tmp.name) / "legacy-jobs",
            {"local": Profile("http://localhost:8080/v1", "mock")},
            self.tmp.name, store=False, autonomy_module=False)
        with patch("hub.console_bridge.subprocess.Popen") as popen:
            procs, calls = [], []
            popen.side_effect = fake_popen_factory(procs, calls=calls)
            j = bridge.start("audit", "local", clarify=False)
            self.assertTrue(j["worker_active"])
            self.assertEqual(j["status"], "queued")
            argv = calls[-1][0][0]
            self.assertEqual(argv[-2], "resume")
        approvals_file = Path(self.tmp.name) / "legacy-jobs" \
            / j["id"] / "approvals.json"
        approvals_file.write_text(json.dumps([{
            "id": "appr7", "status": "pending",
            "action": "write report file",
        }]), encoding="utf-8")
        decided = bridge.decide_approval("appr7", "approve")
        self.assertEqual(decided["status"], "approved")
        verified = bridge.verify(j["id"])
        self.assertEqual(verified["status"], "unknown")

    # ---- Phase A.1: budgets, criteria, terminal, telemetry --------

    def test_budget_validation(self):
        with self.assertRaises(ValueError):
            self.bridge.start("audit", "local",
                              budget_preset="unlimited")
        with self.assertRaises(ValueError):
            self.bridge.start("audit", "local",
                              budgets={"max_calls": -1})
        with self.assertRaises(ValueError):
            self.bridge.start("audit", "local",
                              budgets={"max_cost": "lots"})
        preset, clean = self.bridge._validate_budgets(
            "deep", {"max_calls": 90})
        self.assertEqual(preset, "deep")
        self.assertEqual(clean, {"max_calls": 90})

    def test_budget_presets_shape(self):
        presets = self.bridge.budget_presets()
        for name in ("quick", "standard", "deep"):
            self.assertIn(name, presets)
            self.assertGreater(presets[name]["max_calls"], 0)

    def test_propose_criteria(self):
        out = self.bridge.propose_criteria(
            "Fix the failing tests and write a report")
        criteria = [p["criterion"] for p in out["proposals"]]
        self.assertIn("receipt", criteria)
        self.assertIn("file:artifacts/report.md", criteria)
        self.assertTrue(any(c.startswith("command:")
                            for c in criteria))
        out = self.bridge.propose_criteria(
            "Detect the Hipstreet tablet over ADB")
        criteria = [p["criterion"] for p in out["proposals"]]
        self.assertIn("capability:adb", criteria)
        with self.assertRaises(ValueError):
            self.bridge.propose_criteria("")

    def test_manual_terminal_confined(self):
        # manual_terminal runs a REAL sandboxed command through the
        # executor, so only the job launch is mocked (sandbox
        # probes delegate to the real Popen; a blanket mock would
        # poison the executor's probe cache and misroute the
        # command into the QEMU guest).
        procs = []
        with patch("hub.console_bridge.subprocess.Popen") as popen:
            popen.side_effect = fake_popen_factory(procs)
            j = self.bridge.start("audit", "local", clarify=False)
            procs[0]._rc = 0  # worker exited; terminal is operator-run
        out = self.bridge.manual_terminal(j["id"], "echo hello-manual")
        self.assertEqual(out["actor"], "operator")
        self.assertEqual(out["exit_code"], 0)
        self.assertIn("hello-manual", out["output"])
        with self.assertRaises(ValueError):
            self.bridge.manual_terminal(j["id"], "")

    def test_telemetry_phase_a1_shape(self):
        tele = self.bridge.telemetry(None)
        self.assertIn("inference", tele)
        self.assertIn("budget", tele)
        self.assertIn("isolation", tele)
        self.assertIn("last_call", tele)
        self.assertIn("presets", tele["budget"])
        # Inference state is honest: a dict with availability, never
        # a fabricated "ready" for offline services.
        self.assertIn("available", tele["inference"])


if __name__ == "__main__":
    unittest.main()
