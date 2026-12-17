"""Capability detection/installation, planner prerequisites,
missing-binary recovery, console, memory/skills tools, schedules.

All downloads are hermetic fixtures: a tiny zip with a fake tool
script, pinned by sha256 in the registry for the test's duration
and served by an injected fetcher. No network, no devices.
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import capabilities, planner, policy, scheduler, tools
from hub.engineering import verifier
from hub.engineering.runtime import Runtime
from hub.engineering.store import Store

ADB_SCRIPT = (
    "#!/bin/sh\n"
    "if [ \"$1\" = \"version\" ]; then\n"
    "  echo \"Android Debug Bridge version 1.0.41\"\n"
    "  echo \"Version 37.0.4-17106620\"\n"
    "  exit 0\n"
    "fi\n"
    "if [ \"$1\" = \"devices\" ]; then\n"
    "  echo \"List of devices attached\"\n"
    "  echo \"\"\n"
    "  exit 0\n"
    "fi\n"
    "exit 0\n")


def tool_call(name, args, cid="c1"):
    return {"content": None, "tool_calls": [{
        "id": cid, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


class CapabilityBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "autonomy")
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.data_dir = os.path.join(self._tmp.name, "regula-data")
        self.job_id = self.store.create_job("capability tests")
        self.workspace = os.path.join(self._tmp.name, "ws")
        os.makedirs(self.workspace)

    def fixture_capability(self, name, binary_rel, script,
                           corrupt=False):
        """Pin a hermetic fixture download for ``name``.

        Returns a fetcher serving the fixture bytes. With
        ``corrupt`` the fetcher flips a byte so the pinned sha256
        check must reject the download.
        """
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo(binary_rel)
            info.external_attr = 0o755 << 16
            zf.writestr(info, script)
        payload = buf.getvalue()
        cap = capabilities.REGISTRY[name]
        original = cap.install
        key = capabilities._host_key()
        cap.install = {"kind": "download", "version": "fixture",
                       "platforms": {key: {
                           "url": "https://fixtures.invalid/%s.zip" % name,
                           "sha256": hashlib.sha256(payload).hexdigest(),
                           "size": len(payload), "archive": "zip",
                           "binary_rel": binary_rel,
                           "version": "fixture"}}}
        self.addCleanup(lambda: setattr(cap, "install", original))

        def fetcher(url, dest, timeout=0):
            data = payload
            if corrupt:
                data = payload[:10] + b"X" + payload[11:]
            with open(dest, "wb") as f:
                f.write(data)
            return len(data), url
        return fetcher

    def adb_fetcher(self, corrupt=False):
        return self.fixture_capability(
            "adb", "platform-tools/adb", ADB_SCRIPT, corrupt=corrupt)


class DetectorTests(CapabilityBase):
    def test_detect_present_with_version(self):
        def fake_run(argv, cwd, **kw):
            return {"ok": True, "exit_code": 0,
                    "stdout": "git version 2.43.0", "stderr": ""}
        with patch.object(capabilities, "resolve_binary",
                          return_value="/usr/bin/git"):
            state = capabilities.detect("git", workspace=self.workspace,
                                        run=fake_run)
        self.assertTrue(state["present"])
        self.assertEqual(state["version"], "2.43.0")
        self.assertEqual(state["path"], "/usr/bin/git")
        self.assertEqual(state["source"], "host")

    def test_detect_retries_probe_once_on_failure(self):
        # A resolved binary whose probe times out under load is
        # retried once slower before being declared absent.
        attempts = []

        def flaky_run(argv, cwd, **kw):
            attempts.append(kw.get("timeout"))
            if len(attempts) == 1:
                return {"ok": False, "exit_code": None,
                        "stdout": "", "stderr": "timed out"}
            return {"ok": True, "exit_code": 0,
                    "stdout": "git version 2.43.0", "stderr": ""}
        with patch.object(capabilities, "resolve_binary",
                          return_value="/usr/bin/git"):
            state = capabilities.detect("git", workspace=self.workspace,
                                        run=flaky_run)
        self.assertTrue(state["present"])
        self.assertEqual(attempts, [20, 60])

    def test_detect_missing(self):
        with patch.object(capabilities, "resolve_binary",
                          return_value=None):
            state = capabilities.detect("qemu_arm",
                                        workspace=self.workspace)
        self.assertFalse(state["present"])
        self.assertEqual(state["source"], "missing")
        self.assertFalse(state["workspace_installable"])

    def test_detect_unknown_capability(self):
        state = capabilities.detect("nope", workspace=self.workspace)
        self.assertFalse(state["present"])
        self.assertEqual(state["source"], "unknown")

    def test_detect_all_covers_registry(self):
        rows = capabilities.detect_all(workspace=self.workspace)
        self.assertEqual({r["name"] for r in rows},
                         set(capabilities.REGISTRY))

    def test_host_report_shape(self):
        report = capabilities.host_report(self.workspace,
                                          include_gpu=False)
        self.assertIn("platform", report)
        self.assertIn("capabilities", report)
        self.assertFalse(report["gpu"]["probed"])
        report = capabilities.host_report(self.workspace,
                                          include_gpu=True)
        self.assertTrue(report["gpu"]["probed"])


class InstallerTests(CapabilityBase):
    def test_fixture_install_success_path_wiring_and_receipt(self):
        result = capabilities.install_capability(
            self.store, self.job_id, self.workspace, "adb",
            scope="workspace", fetcher=self.adb_fetcher(),
            data_dir=self.data_dir)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["version"], "37.0.4")
        self.assertTrue(result["sha256"])
        # The installed binary is on the job PATH and probes green.
        path_dirs = capabilities.job_path_dirs(self.store, self.job_id)
        self.assertTrue(any("platform-tools" in d for d in path_dirs),
                        path_dirs)
        state = capabilities.detect("adb", workspace=self.workspace,
                                    path_dirs=path_dirs)
        self.assertTrue(state["present"])
        self.assertEqual(state["source"], "workspace")
        # Install record + signed receipt exist.
        installs = self.store.list_capability_installs(self.job_id)
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0]["status"], "installed")
        self.assertEqual(installs[0]["sha256"], result["sha256"])
        receipts = self.store.list_receipts(self.job_id)
        self.assertTrue(receipts)
        kinds = [e["kind"] for e in self.store.list_events(self.job_id)]
        self.assertIn("capability_install", kinds)

    def test_checksum_mismatch_installs_nothing(self):
        result = capabilities.install_capability(
            self.store, self.job_id, self.workspace, "adb",
            scope="workspace", fetcher=self.adb_fetcher(corrupt=True),
            data_dir=self.data_dir)
        self.assertFalse(result["ok"])
        self.assertIn("sha256 mismatch", result["error"])
        tools_dir = capabilities.job_tools_dir(self.store, self.job_id)
        self.assertFalse(os.path.exists(
            os.path.join(tools_dir, "adb", "platform-tools", "adb")))
        installs = self.store.list_capability_installs(self.job_id)
        self.assertEqual(installs[0]["status"], "failed")
        state = capabilities.detect(
            "adb", workspace=self.workspace,
            path_dirs=capabilities.job_path_dirs(self.store, self.job_id))
        self.assertFalse(state["present"])

    def test_install_confined_to_job_tools_dir(self):
        result = capabilities.install_capability(
            self.store, self.job_id, self.workspace, "adb",
            scope="workspace", fetcher=self.adb_fetcher(),
            data_dir=self.data_dir)
        tools_dir = os.path.abspath(
            capabilities.job_tools_dir(self.store, self.job_id))
        self.assertTrue(os.path.abspath(result["path"]).startswith(
            tools_dir))

    def test_ensure_present_is_noop(self):
        fetcher = self.adb_fetcher()
        capabilities.install_capability(
            self.store, self.job_id, self.workspace, "adb",
            fetcher=fetcher, data_dir=self.data_dir)
        result = capabilities.ensure_capability(
            self.store, self.job_id, self.workspace, "adb",
            fetcher=fetcher, data_dir=self.data_dir)
        self.assertTrue(result["ok"])
        self.assertFalse(result["installed"])

    def test_ensure_workspace_install_disabled_by_profile(self):
        profile = policy.CapabilityProfile(allow_workspace_install=False)
        result = capabilities.ensure_capability(
            self.store, self.job_id, self.workspace, "adb",
            profile=profile, fetcher=self.adb_fetcher(),
            data_dir=self.data_dir)
        self.assertFalse(result["ok"])
        self.assertIn("disabled", result["error"])

    def test_host_install_approval_gate(self):
        # dtc is host-only. The default profile does not enable
        # host installs at all; with allow_install the flow is:
        # needs_approval (nothing installed) -> approve -> install
        # runs (mocked package manager step).
        runtime = Runtime(self.store, data_dir=self.data_dir)
        task = {"id": ""}
        ensured = runtime._ensure_capability_runtime(
            self.job_id, task, "dtc", policy.CapabilityProfile(),
            self.workspace)
        if ensured["status"] == "present":
            self.skipTest("dtc present on this host")
        self.assertEqual(ensured["status"], "failed")
        self.assertIn("allow_install", ensured["detail"])
        profile = policy.CapabilityProfile(allow_install=True)
        ensured = runtime._ensure_capability_runtime(
            self.job_id, task, "dtc", profile, self.workspace)
        self.assertEqual(ensured["status"], "needs_approval")
        approval = ensured["approval"]
        self.assertEqual(approval["status"], "pending")
        self.assertFalse(self.store.list_capability_installs(self.job_id))
        self.store.decide_approval(approval["id"], approved=True)
        with patch.object(capabilities, "_install_host",
                          return_value={"ok": True, "capability": "dtc",
                                        "version": "1.7.0",
                                        "detail": "mocked host install"}):
            ensured = runtime._ensure_capability_runtime(
                self.job_id, task, "dtc", profile, self.workspace)
        self.assertEqual(ensured["status"], "installed")

    def test_host_install_without_recipe_fails_honestly(self):
        # nvidia_smi ships with the GPU driver: no recipe, so the
        # harness must say so instead of raising a dead approval.
        runtime = Runtime(self.store, data_dir=self.data_dir)
        ensured = runtime._ensure_capability_runtime(
            self.job_id, {"id": ""}, "nvidia_smi",
            policy.CapabilityProfile(), self.workspace)
        if ensured["status"] == "present":
            self.skipTest("nvidia-smi present on this host")
        self.assertEqual(ensured["status"], "failed")
        self.assertIn("NVIDIA driver", ensured["detail"])


class PlannerPrerequisiteTests(CapabilityBase):
    def test_hipstreet_chain_complete(self):
        tasks = planner.prerequisite_tasks(
            "detect my Hipstreet tablet and prepare a bootable "
            "Alpine image with a sunxi kernel")
        kinds = [t.get("kind") or "model" for t in tasks]
        self.assertEqual(kinds[0], "detect_host")
        self.assertIn("detect_tablet", kinds)
        self.assertIn("adb_audit", kinds)
        caps = [t.get("capability") for t in tasks
                if t.get("kind") == "ensure_capability"]
        self.assertIn("adb", caps)
        self.assertIn("arm_cross_gcc", caps)
        titles = [t["title"] for t in tasks]
        for expected in ("Identify tablet board and drivers",
                         "Research Linux-sunxi and U-Boot compatibility",
                         "Build kernel and root filesystem",
                         "Produce Alpine microSD image plan"):
            self.assertIn(expected, titles)
        # One dependency chain, rooted at host detection.
        self.assertEqual(tasks[0]["depends_on"], [])
        for prev, cur in zip(tasks, tasks[1:]):
            self.assertEqual(cur["depends_on"], [prev["id"]])

    def test_prerequisites_added_when_model_omits_them(self):
        def provider_complete(request):
            plan = {"tasks": [{"id": "task-1", "title": "write notes",
                               "depends_on": [],
                               "acceptance_criteria": []}]}
            return {"message": {"content": json.dumps(plan)}}
        tasks, source = planner.plan_objective(
            "use adb to audit the attached android tablet",
            provider_complete=provider_complete)
        self.assertEqual(source, "provider")
        kinds = [t.get("kind") or "model" for t in tasks]
        self.assertEqual(kinds[0], "detect_host")
        self.assertIn("adb_audit", kinds)
        self.assertEqual(tasks[-1]["title"], "write notes")
        self.assertEqual(tasks[-1]["depends_on"], [tasks[-2]["id"]])

    def test_job_criteria_attach_to_model_task_not_prereq(self):
        tasks, _source = planner.plan_objective(
            "write out.txt", provider_complete=None,
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "hi"}])
        model = [t for t in tasks if not t.get("kind")]
        self.assertEqual(len(model), 1)
        self.assertEqual(model[0]["criteria"][0]["type"], "file_contains")
        # Job criteria merge into the last model task even when
        # scaffold/model tasks carry criteria of their own.
        def provider_complete(request):
            plan = {"tasks": [{"id": "task-1", "title": "write notes",
                               "depends_on": [],
                               "acceptance_criteria": [
                                   {"type": "file_exists",
                                    "path": "notes.txt"}]}]}
            return {"message": {"content": json.dumps(plan)}}
        tasks, _source = planner.plan_objective(
            "write notes", provider_complete=provider_complete,
            criteria=["receipt"])
        last_model = [t for t in tasks if not t.get("kind")][-1]
        types = [c["type"] for c in last_model["criteria"]]
        self.assertIn("file_exists", types)
        self.assertIn("receipt_verified", types)

    def test_required_capabilities_signals(self):
        caps = planner.required_capabilities(
            "compile the kernel with a device tree for the tablet")
        for expected in ("adb", "arm_cross_gcc", "dtc", "make", "gcc"):
            self.assertIn(expected, caps)

    def test_detection_only_capabilities_get_no_ensure_step(self):
        # nvidia_smi ships with the GPU driver: detect_host probes
        # and records it, but no ensure step is generated (it could
        # never succeed on a GPU-less host).
        caps = planner.required_capabilities(
            "detect the host and GPU, then write a report")
        self.assertNotIn("nvidia_smi", caps)
        tasks = planner.prerequisite_tasks(
            "detect the host and GPU, then write a report")
        self.assertEqual([t["kind"] for t in tasks], ["detect_host"])


class RuntimeRecoveryTests(CapabilityBase):
    def _runtime(self, responses, fetcher):
        state = {"i": 0}

        def provider(request):
            if "tools" not in request:
                return {"message": {"content": "no plan"},
                        "usage": {"total_tokens": 2},
                        "provider": "mock", "model": "mock-1"}
            i = state["i"]
            state["i"] += 1
            message = responses[min(i, len(responses) - 1)]
            return {"message": message, "usage": {"total_tokens": 5},
                    "provider": "mock", "model": "mock-1"}
        return Runtime(self.store, data_dir=self.data_dir,
                       provider=provider, capability_fetcher=fetcher)

    def test_missing_binary_install_retry_verified(self):
        # The mission text does not trigger the adb prerequisite,
        # so when the model calls diagnose(adb_devices) with adb
        # absent, the runtime itself must detect the missing
        # capability, install it, and retry the step.
        runtime = self._runtime([
            tool_call("diagnose", {"check": "adb_devices"}),
            tool_call("write_file",
                      {"path": "artifacts/report.md",
                       "content": "Devices listed via the debug bridge.\n"},
                      cid="c2"),
            {"content": "Devices listed; report written."},
        ], fetcher=self.adb_fetcher())
        job_id = runtime.create_job(
            "check the machine and write a short report",
            criteria=["contains:artifacts/report.md:debug bridge",
                      "receipt"],
            profile=policy.CapabilityProfile(allow_host_diagnostics=True))
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete",
                         job.get("error"))
        kinds = [e["kind"] for e in self.store.list_events(job_id)]
        self.assertIn("capability_missing", kinds)
        self.assertIn("capability_install", kinds)
        self.assertIn("tool_output", kinds)
        installs = self.store.list_capability_installs(job_id)
        self.assertTrue(any(r["capability"] == "adb"
                            and r["status"] == "installed"
                            for r in installs))
        # The retried diagnose result reached the model with the
        # recovery note attached.
        messages = json.dumps(job["messages"])
        self.assertIn("capability_recovery", messages)

    def test_run_console_pipes_and_streams_output(self):
        runtime = self._runtime([
            tool_call("run_console",
                      {"command": "echo hello | tr a-z A-Z > out.txt && cat out.txt"}),
            {"content": "console done"},
        ], fetcher=None)
        job_id = runtime.create_job(
            "run a shell pipeline",
            criteria=[{"type": "file_contains", "path": "out.txt",
                       "text": "HELLO"}])
        job = runtime.run_job(job_id)
        self.assertEqual(job["status"], "verified_complete",
                         job.get("error"))
        with open(os.path.join(job["workspace"], "out.txt")) as f:
            self.assertEqual(f.read().strip(), "HELLO")
        outputs = [e for e in self.store.list_events(job_id)
                   if e["kind"] == "tool_output"]
        self.assertTrue(outputs)
        self.assertIn("HELLO", outputs[0]["data"]["output"])


class VerifierCapabilityTests(CapabilityBase):
    def test_capability_criterion_pass_and_fail(self):
        capabilities.install_capability(
            self.store, self.job_id, self.workspace, "adb",
            fetcher=self.adb_fetcher(), data_dir=self.data_dir)
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            ["capability:adb"], data_dir=self.data_dir)
        self.assertTrue(outcome["verified"], outcome)
        outcome = verifier.verify_criteria(
            self.store, self.job_id, self.workspace,
            [{"type": "capability_present", "capability": "qemu_arm"}],
            data_dir=self.data_dir)
        self.assertFalse(outcome["verified"])


class ToolSurfaceTests(CapabilityBase):
    def setUp(self):
        super().setUp()
        self.ctx = tools.ToolContext(
            self.workspace, store=self.store, job_id=self.job_id,
            data_dir=self.data_dir,
            path_dirs=capabilities.job_path_dirs(self.store, self.job_id),
            tools_dir=capabilities.job_tools_dir(self.store, self.job_id),
            capability_fetcher=self.adb_fetcher())

    def test_registry_covers_parity_tools(self):
        names = {s["function"]["name"] for s in tools.tool_schemas()}
        for expected in ("detect_capabilities", "install_capability",
                         "run_console", "git_log", "git_commit",
                         "memory_search", "list_skills",
                         "delegate_task", "verify_task",
                         "browser_automation", "web_research",
                         "ssh_run", "adb_audit"):
            self.assertIn(expected, names)

    def test_detect_capabilities_tool(self):
        result = tools.execute_tool(self.ctx, "detect_capabilities",
                                    {"names": ["adb", "git"]})
        self.assertTrue(result["ok"])
        self.assertIn("adb", result["missing"])

    def test_install_capability_tool_workspace_scope(self):
        result = tools.execute_tool(self.ctx, "install_capability",
                                    {"capability": "adb"})
        self.assertTrue(result["ok"], result)
        result = tools.execute_tool(self.ctx, "detect_capabilities",
                                    {"names": ["adb"]})
        self.assertEqual(result["missing"], [])

    def test_install_capability_tool_host_scope_gated(self):
        result = tools.execute_tool(
            self.ctx, "install_capability",
            {"capability": "dtc", "scope": "host"})
        self.assertFalse(result["ok"])

    def test_git_commit_and_log(self):
        import subprocess
        subprocess.run(["git", "init", "-q"], cwd=self.workspace,
                       check=True)
        tools.execute_tool(self.ctx, "write_file",
                           {"path": "a.txt", "content": "one\n"})
        result = tools.execute_tool(self.ctx, "git_commit",
                                    {"message": "initial commit"})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["commit"])
        log = tools.execute_tool(self.ctx, "git_log", {"limit": 5})
        self.assertTrue(log["ok"])
        self.assertIn("initial commit", log["stdout"])

    def test_memory_search_and_skills(self):
        self.store.add_task_memory(self.job_id,
                                   "adb audit found Allwinner A13",
                                   kind="finding")
        self.store.add_procedure("adb audit workflow",
                                 [{"tool": "adb_audit"}],
                                 job_id=self.job_id)
        result = tools.execute_tool(self.ctx, "memory_search",
                                    {"query": "adb audit"})
        self.assertTrue(result["ok"])
        sources = {h["source"] for h in result["hits"]}
        self.assertIn("task_memory", sources)
        self.assertIn("procedure", sources)
        skill_dir = os.path.join(self.workspace, "skills", "sunxi")
        os.makedirs(skill_dir)
        with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
            f.write("# Sunxi bring-up\nUse FEL mode for recovery.\n")
        result = tools.execute_tool(self.ctx, "list_skills", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["skills"][0]["name"], "sunxi")
        self.assertEqual(result["skills"][0]["title"], "Sunxi bring-up")

    def test_web_research_search_fixture(self):
        from hub.engineering.tools import browser as browser_tools
        html = (
            '<a class="result__a" '
            'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com'
            '%2Fpage">Example &amp; Page</a>'
            '<a class="result__snippet">A snippet about the page.</a>')

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                return html.encode("utf-8")
        with patch.object(browser_tools, "_open_url",
                          return_value=FakeResponse()):
            result = tools.execute_tool(self.ctx, "web_research",
                                        {"query": "example page"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["results"][0]["url"],
                         "https://example.com/page")
        self.assertEqual(result["results"][0]["title"], "Example & Page")
        self.assertIn("snippet", result["results"][0]["snippet"])

    def test_browser_automation_missing_playwright(self):
        with patch.dict(sys.modules, {"playwright": None,
                                      "playwright.sync_api": None}):
            result = tools.execute_tool(
                self.ctx, "browser_automation",
                {"url": "https://example.com/"})
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("missing_binary"), "playwright")


class ScheduleTests(CapabilityBase):
    def test_schedule_tick_creates_job_and_advances(self):
        runtime = Runtime(self.store, data_dir=self.data_dir)
        schedule_id = self.store.create_schedule(
            "nightly workspace audit", interval_s=3600,
            next_run_at=1000.0)
        created = scheduler.tick(self.store, lambda: runtime, now=2000.0)
        self.assertEqual(len(created), 1)
        schedule = self.store.get_schedule(schedule_id)
        self.assertEqual(schedule["last_job_id"], created[0])
        self.assertEqual(schedule["next_run_at"], 2000.0 + 3600)
        # Not due again at the same instant.
        self.assertEqual(scheduler.tick(self.store, lambda: runtime,
                                        now=2000.0), [])
        # Disabled schedules never fire.
        self.store.set_schedule_enabled(schedule_id, False)
        self.assertEqual(scheduler.tick(self.store, lambda: runtime,
                                        now=999999.0), [])
        self.assertTrue(self.store.delete_schedule(schedule_id))
        self.assertIsNone(self.store.get_schedule(schedule_id))


class StoreMigrationTests(CapabilityBase):
    def test_v1_database_migrates_in_place(self):
        import sqlite3
        legacy = os.path.join(self._tmp.name, "legacy")
        os.makedirs(legacy)
        conn = sqlite3.connect(os.path.join(legacy, "jobs.db"))
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "INSERT INTO meta VALUES('schema_version','1');"
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, goal TEXT NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'queued',"
            " workspace TEXT NOT NULL DEFAULT '',"
            " project_path TEXT NOT NULL DEFAULT '',"
            " parent_job_id TEXT NOT NULL DEFAULT '',"
            " depth INTEGER NOT NULL DEFAULT 0,"
            " config_json TEXT NOT NULL DEFAULT '{}',"
            " messages_json TEXT NOT NULL DEFAULT '[]',"
            " pending_json TEXT NOT NULL DEFAULT '[]',"
            " calls INTEGER NOT NULL DEFAULT 0,"
            " usage_json TEXT NOT NULL DEFAULT '{}',"
            " report TEXT NOT NULL DEFAULT '',"
            " error TEXT NOT NULL DEFAULT '',"
            " criteria_json TEXT NOT NULL DEFAULT '[]',"
            " extra_json TEXT NOT NULL DEFAULT '{}',"
            " created_at REAL NOT NULL, updated_at REAL NOT NULL,"
            " started_at REAL, finished_at REAL);"
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, job_id TEXT NOT NULL,"
            " title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',"
            " status TEXT NOT NULL DEFAULT 'pending',"
            " depends_on_json TEXT NOT NULL DEFAULT '[]',"
            " criteria_json TEXT NOT NULL DEFAULT '[]',"
            " complexity TEXT NOT NULL DEFAULT 'normal',"
            " attempts INTEGER NOT NULL DEFAULT 0,"
            " result TEXT NOT NULL DEFAULT '',"
            " created_at REAL NOT NULL, updated_at REAL NOT NULL);")
        conn.commit()
        conn.close()
        store = Store(legacy)
        try:
            job_id = store.create_job("migrated")
            task_id = store.create_task(
                job_id, "ensure adb", kind="ensure_capability",
                capability="adb")
            task = store.get_task(task_id)
            self.assertEqual(task["kind"], "ensure_capability")
            self.assertEqual(task["capability"], "adb")
            self.assertEqual(store.list_capability_installs(job_id), [])
            self.assertEqual(store.list_schedules(), [])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
