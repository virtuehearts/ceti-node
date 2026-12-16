"""Engineering tools: registry, execution isolation, ssh/adb/browser
boundaries (all mocked — no network, no devices)."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import tools
from hub.engineering.store import Store


class ToolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(os.path.join(self._tmp.name, "autonomy"))
        self.addCleanup(self.store.close)
        self.job_id = self.store.create_job("tools")
        self.workspace = os.path.join(self._tmp.name, "ws")
        os.makedirs(self.workspace)
        self.data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(self.data_dir)
        self.ctx = tools.ToolContext(self.workspace, store=self.store,
                                     job_id=self.job_id,
                                     data_dir=self.data_dir)

    def test_registry_schemas_and_validation(self):
        schemas = tools.tool_schemas()
        names = {s["function"]["name"] for s in schemas}
        for expected in ("list_files", "search_code", "read_file",
                         "read_document", "write_file", "edit_file",
                         "patch_file", "git_status", "git_diff",
                         "run_python", "run_tests", "run_build",
                         "run_command", "install_dependencies",
                         "diagnose", "adb_audit", "ssh_run",
                         "web_research", "fetch_url",
                         "browser_automation", "create_artifact",
                         "verify_task", "delegate_task", "tool_discovery"):
            self.assertIn(expected, names)
        bad = tools.execute_tool(self.ctx, "read_file", {"path": 3})
        self.assertFalse(bad["ok"])
        unknown = tools.execute_tool(self.ctx, "rm_rf", {})
        self.assertFalse(unknown["ok"])

    def test_write_patch_and_snapshot(self):
        tools.execute_tool(self.ctx, "write_file",
                           {"path": "a.txt", "content": "one\ntwo\n"})
        result = tools.execute_tool(
            self.ctx, "patch_file",
            {"path": "a.txt",
             "diff": "@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"})
        self.assertTrue(result["ok"])
        read = tools.execute_tool(self.ctx, "read_file", {"path": "a.txt"})
        self.assertIn("TWO", read["content"])
        self.assertIsNotNone(self.store.latest_checkpoint(self.job_id))

    def test_file_writes_emit_diff_events(self):
        # The console's File diffs pane renders `diff` job events;
        # file-mutating tools must emit them (E2E finding: the
        # pane stayed empty because no diff events existed).
        result = tools.execute_tool(
            self.ctx, "write_file",
            {"path": "d.txt", "content": "alpha\nbeta\n"})
        self.assertTrue(result["ok"])
        self.assertIn("@@", result.get("diff") or "")
        self.assertIn("+alpha", result["diff"])
        result = tools.execute_tool(
            self.ctx, "edit_file",
            {"path": "d.txt", "old_text": "beta",
             "new_text": "BETA"})
        self.assertTrue(result["ok"])
        self.assertIn("-beta", result["diff"])
        self.assertIn("+BETA", result["diff"])
        events = self.store.list_events(self.job_id)
        diffs = [e for e in events if e.get("kind") == "diff"]
        self.assertEqual(len(diffs), 2)
        self.assertIn("+BETA", diffs[-1].get("detail") or
                      diffs[-1].get("result") or "")
        # A no-change write emits no diff event.
        tools.execute_tool(self.ctx, "write_file",
                           {"path": "d.txt",
                            "content": "alpha\nBETA\n"})
        events = self.store.list_events(self.job_id)
        self.assertEqual(
            len([e for e in events if e.get("kind") == "diff"]), 2)

    def test_run_python_and_tests_and_build(self):
        tools.execute_tool(self.ctx, "write_file",
                           {"path": "mod.py", "content": "VALUE = 41\n"})
        tools.execute_tool(self.ctx, "write_file", {
            "path": "tests/test_mod.py",
            "content": "import unittest\nimport mod\n\n"
                       "class T(unittest.TestCase):\n"
                       "    def test_v(self):\n"
                       "        self.assertEqual(mod.VALUE + 1, 42)\n"})
        result = tools.execute_tool(self.ctx, "run_python",
                                    {"code": "print(6 * 7)"})
        self.assertTrue(result["ok"], result)
        self.assertIn("42", result["stdout"])
        tests = tools.execute_tool(self.ctx, "run_tests", {"path": "tests"})
        self.assertTrue(tests["tests_ok"], tests)
        self.assertEqual(tests["tests_run"], 1)
        build = tools.execute_tool(self.ctx, "run_build", {})
        self.assertTrue(build["ok"], build)

    def test_run_command_argv_and_shell_kinds(self):
        result = tools.execute_tool(
            self.ctx, "run_command",
            {"argv": [sys.executable, "-c", "print('argv-ok')"]})
        self.assertTrue(result["ok"])
        self.assertIn("argv-ok", result["stdout"])
        result = tools.execute_tool(
            self.ctx, "run_command",
            {"command": "echo shell-ok", "shell_kind": "bash"})
        if os.name != "nt":
            self.assertTrue(result["ok"], result)
            self.assertIn("shell-ok", result["stdout"])
        result = tools.execute_tool(
            self.ctx, "run_command",
            {"command": "echo x", "shell_kind": "cmd"})
        if os.name != "nt":
            self.assertTrue(result.get("unavailable"))

    def test_env_scrubbed_no_secrets(self):
        os.environ["CETI_TEST_SECRET_KEY"] = "supersecretvalue"
        try:
            result = tools.execute_tool(
                self.ctx, "run_python",
                {"code": "import os; print(os.environ.get('CETI_TEST_SECRET_KEY'))"})
        finally:
            os.environ.pop("CETI_TEST_SECRET_KEY", None)
        self.assertIn("None", result["stdout"])

    def test_git_tools_not_a_repo(self):
        result = tools.execute_tool(self.ctx, "git_status", {})
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("not_a_repo"))

    def test_read_document_pdf_and_json(self):
        tools.execute_tool(self.ctx, "write_file",
                           {"path": "doc.json", "content": '{"a": 1}'})
        result = tools.execute_tool(self.ctx, "read_document",
                                    {"path": "doc.json"})
        self.assertIn('"a": 1', result["content"])
        # Minimal uncompressed PDF with a Tj string.
        pdf = (b"%PDF-1.1\n1 0 obj<<>>endobj\nstream\n"
               b"BT (Hello PDF) Tj ET\nendstream\n%%EOF")
        with open(os.path.join(self.workspace, "doc.pdf"), "wb") as f:
            f.write(pdf)
        result = tools.execute_tool(self.ctx, "read_document",
                                    {"path": "doc.pdf"})
        self.assertIn("Hello PDF", result["content"])

    def test_install_requires_consumed_approval(self):
        # Host-scope installs still require a consumed approval.
        result = tools.execute_tool(
            self.ctx, "install_dependencies",
            {"packages": ["requests"], "scope": "host"})
        self.assertFalse(result["ok"])
        # Workspace-scope installs are autonomous: they target the
        # job venv only (mocked here — no network in tests).
        from hub.engineering import capabilities
        from hub.engineering.tools import shell as shell_tools
        with patch.object(capabilities, "ensure_venv",
                          return_value=(True, "/venv/bin/python", "ok")), \
                patch.object(shell_tools, "_run",
                             return_value={"ok": True, "exit_code": 0,
                                           "stdout": "", "stderr": ""}) \
                as mock_run:
            result = tools.execute_tool(
                self.ctx, "install_dependencies",
                {"packages": ["requests"], "scope": "workspace"})
            self.assertTrue(result["ok"])
            self.assertEqual(result["scope"], "workspace")
            argv = mock_run.call_args.args[1]
            self.assertEqual(argv[0], "/venv/bin/python")

    def test_adb_audit_fixed_argv_and_serial_gate(self):
        denied = tools.execute_tool(self.ctx, "adb_audit",
                                    {"serial": "; reboot"})
        self.assertFalse(denied["ok"])
        from hub.engineering.tools import adb as adb_tools
        with patch.object(adb_tools._executor, "run_argv") as mock:
            mock.return_value = {"ok": True, "exit_code": 0,
                                 "stdout": "model", "stderr": ""}
            result = tools.execute_tool(
                self.ctx, "adb_audit",
                {"serial": "serial123", "checks": ["model"]})
            self.assertTrue(result["ok"])
            argv = mock.call_args.args[0]
            self.assertEqual(argv, ["adb", "-s", "serial123", "shell",
                                    "getprop", "ro.product.model"])

    def test_ssh_run_stored_host_only_mocked(self):
        from hub.sshterm import SshStore
        store = SshStore(self.data_dir)
        store.save_host({"id": "box1", "host": "192.0.2.10",
                         "port": 22, "username": "op"})
        ctx = tools.ToolContext(self.workspace, store=self.store,
                                job_id=self.job_id, data_dir=self.data_dir,
                                approval_consumed=True)
        from hub.engineering.tools import ssh as ssh_tools
        with patch.object(ssh_tools.subprocess, "run") as mock:
            mock.return_value.returncode = 0
            mock.return_value.stdout = "Linux"
            mock.return_value.stderr = ""
            result = tools.execute_tool(
                ctx, "ssh_run", {"host_id": "box1", "argv": ["uname", "-a"]})
            self.assertTrue(result["ok"])
            argv = mock.call_args.args[0]
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("192.0.2.10", argv)
            self.assertFalse(mock.call_args.kwargs["shell"])
        missing = tools.execute_tool(ctx, "ssh_run",
                                     {"host_id": "missing", "argv": ["id"]})
        self.assertFalse(missing["ok"])

    def test_browser_automation_honest_unavailable(self):
        import importlib.util
        if importlib.util.find_spec("playwright") is not None:
            self.skipTest("playwright installed; unavailable path not exercised")
        result = tools.execute_tool(
            self.ctx, "browser_automation",
            {"url": "https://example.invalid/"})
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("unavailable"))

    def test_fetch_url_mocked_untrusted(self):
        from hub.engineering.tools import browser as browser_tools

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=-1):
                return b"<html><body><script>evil()</script>Research text</body></html>"

            def geturl(self):
                return "https://example.invalid/x"

            @property
            def headers(self):
                class H:
                    def get_content_type(self):
                        return "text/html"
                return H()
        with patch.object(browser_tools, "_open_url",
                          return_value=FakeResponse()):
            result = tools.execute_tool(
                self.ctx, "fetch_url", {"url": "https://example.invalid/x"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["untrusted"])
        self.assertIn("Research text", result["content"])
        self.assertNotIn("evil()", result["content"])
        cred = tools.execute_tool(
            self.ctx, "fetch_url",
            {"url": "https://user:pass@example.invalid/"})
        self.assertFalse(cred["ok"])

    def test_create_artifact_records_row(self):
        result = tools.execute_tool(
            self.ctx, "create_artifact",
            {"name": "report.md", "content": "# Report\n"})
        self.assertTrue(result["ok"])
        artifacts = self.store.list_artifacts(self.job_id)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["sha256"], result["sha256"])

    def test_codeagent_registry_adapter_preserves_legacy(self):
        os.environ["HUB_DATA_DIR"] = os.path.join(self._tmp.name, "hubdata")
        try:
            from hub import codeagent
            wf = codeagent.WorkFolder("adapter-test")
            legacy = codeagent.execute_tool(
                wf, "write_file", {"path": "x.py", "content": "x = 1\n"})
            self.assertIn("wrote", legacy)
            registered = codeagent.execute_registered_tool(
                wf, "write_file", {"path": "y.py", "content": "y = 2\n"})
            self.assertTrue(registered["ok"])
            extended = codeagent.execute_registered_tool(
                wf, "git_status", {})
            self.assertTrue(extended.get("not_a_repo"))
            schemas = codeagent.tool_registry()
            self.assertGreater(len(schemas), len(codeagent.TOOLS))
        finally:
            os.environ.pop("HUB_DATA_DIR", None)


if __name__ == "__main__":
    unittest.main()
