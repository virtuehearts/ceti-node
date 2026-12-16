"""Tests for engineering/tablet/adb_audit.py.

Safety properties under test:
  * fixed argv only (exact command lists pinned),
  * serial injection rejected (shell metacharacters, option injection),
  * no shell is ever requested,
  * dry-run writes a fixture report and runs no external command,
  * execute mode runs only the fixed commands, with a scrubbed env,
  * no device-write command exists anywhere in the argv surface.

Run: python -m unittest discover -s engineering/tablet/tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import adb_audit


class FakeCompleted:
    def __init__(self, argv, returncode=0, stdout="", stderr=""):
        self.args = argv
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class RecordingRunner:
    """Mock subprocess.run: records calls, returns canned output."""

    def __init__(self, stdout_by_tail=None):
        self.calls = []
        self.stdout_by_tail = stdout_by_tail or {}

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        tail = tuple(argv[3:]) if len(argv) > 3 else tuple(argv[1:])
        stdout = self.stdout_by_tail.get(tail, "canned output\n")
        if argv[1:3] == ["devices", "-l"]:
            stdout = ("List of devices attached\n"
                      "TESTSERIAL1\tdevice model:TEST\n")
        return FakeCompleted(argv, stdout=stdout)


class SerialValidationTests(unittest.TestCase):
    def test_valid_serials_accepted(self):
        for serial in ("TESTSERIAL1", "emulator-5554", "192.168.1.5:5555",
                       "a.b_c-1"):
            self.assertEqual(adb_audit.validate_serial(serial), serial)

    def test_shell_metacharacters_rejected(self):
        for serial in ("x; rm -rf /", "x && id", "x|id", "x$(id)",
                       "x`id`", "x id", "x\nid", "x'id'", 'x"id"',
                       "x>file", "x<file", "x*"):
            with self.assertRaises(ValueError, msg=serial):
                adb_audit.validate_serial(serial)

    def test_option_injection_rejected(self):
        for serial in ("-s", "--help", "-e", ""):
            with self.assertRaises(ValueError, msg=serial):
                adb_audit.validate_serial(serial)

    def test_non_string_rejected(self):
        with self.assertRaises(ValueError):
            adb_audit.validate_serial(None)
        with self.assertRaises(ValueError):
            adb_audit.validate_serial(1234)


class FixedArgvTests(unittest.TestCase):
    def test_devices_argv_exact(self):
        self.assertEqual(adb_audit.build_devices_argv(),
                         ["adb", "devices", "-l"])

    def test_device_argvs_exact(self):
        expected = [
            ("build_display_id",
             ["adb", "-s", "S1", "shell", "getprop",
              "ro.build.display.id"]),
            ("cpuinfo",
             ["adb", "-s", "S1", "shell", "cat", "/proc/cpuinfo"]),
            ("meminfo",
             ["adb", "-s", "S1", "shell", "cat", "/proc/meminfo"]),
            ("partitions",
             ["adb", "-s", "S1", "shell", "cat", "/proc/partitions"]),
            ("uname", ["adb", "-s", "S1", "shell", "uname", "-a"]),
            ("mounts",
             ["adb", "-s", "S1", "shell", "cat", "/proc/mounts"]),
        ]
        self.assertEqual(adb_audit.all_device_argvs("S1"), expected)

    def test_no_device_write_commands_exist(self):
        forbidden = {"push", "install", "uninstall", "reboot", "root",
                     "remount", "sideload", "flash", "erase", "format",
                     "dd", "mkfs", "mount", "umount", "rm", "mv", "cp",
                     "chmod", "chown", "setprop", "settings", "pm",
                     "am", "input", "svc"}
        argvs = [adb_audit.build_devices_argv()]
        argvs += [argv for _, argv in adb_audit.all_device_argvs("S1")]
        for argv in argvs:
            for token in argv:
                self.assertNotIn(token, forbidden,
                                 "forbidden token %r in %r" % (token, argv))

    def test_serial_only_in_dash_s_position(self):
        for _, argv in adb_audit.all_device_argvs("SERIALXYZ"):
            self.assertEqual(argv.count("SERIALXYZ"), 1)
            self.assertEqual(argv[argv.index("SERIALXYZ") - 1], "-s")


class RunFixedTests(unittest.TestCase):
    def test_no_shell_and_scrubbed_env(self):
        runner = RecordingRunner()
        os.environ["FAKE_PROVIDER_KEY"] = "should-not-leak"
        try:
            adb_audit.run_fixed(["adb", "devices", "-l"], runner=runner)
        finally:
            del os.environ["FAKE_PROVIDER_KEY"]
        argv, kwargs = runner.calls[0]
        self.assertIs(kwargs["shell"], False)
        self.assertNotIn("FAKE_PROVIDER_KEY", kwargs["env"])
        self.assertTrue(set(kwargs["env"]).issubset(
            set(adb_audit.ENV_ALLOWLIST)))

    def test_timeout_is_capped(self):
        runner = RecordingRunner()
        adb_audit.run_fixed(["adb", "devices", "-l"], timeout=99999,
                            runner=runner)
        self.assertLessEqual(runner.calls[0][1]["timeout"],
                             adb_audit.MAX_TIMEOUT)

    def test_missing_executable_recorded_not_raised(self):
        def runner(argv, **kwargs):
            raise FileNotFoundError(argv[0])
        result = adb_audit.run_fixed(["adb", "devices", "-l"],
                                     runner=runner)
        self.assertIn("not found", result["error"])
        self.assertIsNone(result["returncode"])

    def test_timeout_recorded_not_raised(self):
        def runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        result = adb_audit.run_fixed(["adb", "devices", "-l"],
                                     runner=runner)
        self.assertIn("timed out", result["error"])

    def test_output_capped_and_hashed(self):
        runner = RecordingRunner()
        runner.stdout_by_tail = {("devices", "-l"): "x" * 200000}
        # devices argv tail handling: use direct runner instead
        def big_runner(argv, **kwargs):
            return FakeCompleted(argv, stdout="x" * 200000)
        result = adb_audit.run_fixed(["adb", "devices", "-l"],
                                     runner=big_runner)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["stdout"]),
                         adb_audit.MAX_OUTPUT_CHARS)
        self.assertEqual(len(result["stdout_sha256"]), 64)


class DryRunTests(unittest.TestCase):
    def test_dry_run_writes_fixture_report_and_runs_nothing(self):
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "audit")
            code = adb_audit.main(["--out-dir", out], runner=runner)
            self.assertEqual(code, 0)
            self.assertEqual(runner.calls, [])  # nothing executed
            with open(os.path.join(out, "HARDWARE.md"),
                      encoding="utf-8") as fh:
                md = fh.read()
            with open(os.path.join(out, "audit-evidence.json"),
                      encoding="utf-8") as fh:
                evidence = json.load(fh)
        self.assertIn("DRY-RUN FIXTURE REPORT", md)
        self.assertEqual(evidence["mode"], "dry-run-fixture")
        self.assertFalse(evidence["safety"]["device_writes"])
        self.assertFalse(evidence["safety"]["shell_used"])
        self.assertTrue(evidence["unresolved_questions"])
        self.assertIn("FIXTURE", md)

    def test_dry_run_with_serial_still_runs_nothing(self):
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as tmp:
            code = adb_audit.main(
                ["--serial", "TESTSERIAL1", "--out-dir", tmp],
                runner=runner)
            self.assertEqual(code, 0)
            self.assertEqual(runner.calls, [])


class ExecuteModeTests(unittest.TestCase):
    def test_execute_without_serial_runs_devices_only(self):
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as tmp:
            code = adb_audit.main(["--execute", "--out-dir", tmp],
                                  runner=runner)
            self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in runner.calls],
                         [["adb", "devices", "-l"]])

    def test_execute_with_serial_runs_fixed_set(self):
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as tmp:
            code = adb_audit.main(
                ["--execute", "--serial", "TESTSERIAL1",
                 "--out-dir", tmp], runner=runner)
            self.assertEqual(code, 0)
            with open(os.path.join(tmp, "audit-evidence.json"),
                      encoding="utf-8") as fh:
                evidence = json.load(fh)
        ran = [c[0] for c in runner.calls]
        expected = [["adb", "devices", "-l"]] + [
            argv for _, argv in adb_audit.all_device_argvs("TESTSERIAL1")]
        self.assertEqual(ran, expected)
        self.assertEqual(evidence["mode"], "execute")
        for _, kwargs in runner.calls:
            self.assertIs(kwargs["shell"], False)

    def test_execute_rejects_injected_serial_before_running(self):
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as tmp:
            code = adb_audit.main(
                ["--execute", "--serial", "x; id", "--out-dir", tmp],
                runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(runner.calls, [])

    def test_host_gpu_uses_fixed_argv(self):
        runner = RecordingRunner()
        with tempfile.TemporaryDirectory() as tmp:
            adb_audit.main(["--execute", "--host-gpu", "--out-dir", tmp],
                           runner=runner)
        gpu_calls = [c[0] for c in runner.calls
                     if c[0][0] == "nvidia-smi"]
        self.assertEqual(gpu_calls, [list(adb_audit.HOST_GPU_ARGV)])


class ParseAndAssessTests(unittest.TestCase):
    def test_parse_fixture(self):
        results = adb_audit.fixture_results("TESTSERIAL1")
        parsed = adb_audit.parse_evidence(results)
        self.assertEqual(parsed["cpuinfo"]["hardware"], "sun5i")
        self.assertAlmostEqual(parsed["mem_total_mb"], 498.0, places=0)
        self.assertEqual(parsed["partitions"][0]["name"], "nand")
        self.assertIn("3.0.8+", parsed["uname"])

    def test_hypotheses_are_conservative(self):
        parsed = adb_audit.parse_evidence(
            adb_audit.fixture_results("TESTSERIAL1"))
        for item in adb_audit.assess_hypotheses(parsed):
            # Fixture evidence can never "confirm" a hypothesis.
            self.assertNotEqual(item["status"], "confirmed")

    def test_empty_evidence_leaves_hypotheses_unresolved(self):
        for item in adb_audit.assess_hypotheses({}):
            self.assertEqual(item["status"], "unresolved")


class SourceHygieneTests(unittest.TestCase):
    def test_source_never_requests_a_shell(self):
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "adb_audit.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("shell=True", source)
        self.assertNotIn("os.system", source)
        self.assertNotIn("os.popen", source)


if __name__ == "__main__":
    unittest.main()
