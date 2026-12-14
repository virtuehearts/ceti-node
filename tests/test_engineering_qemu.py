"""Phase A.1 QEMU sandbox backend tests.

Unit tests cover platform selection (win32 WHPX, fail-closed
without QEMU, policy genuineness). Integration tests boot the
real guest when QEMU + a built guest image are present and
verify confinement from inside the VM; they skip honestly
otherwise. Task 3 adds toolchain-guest tests: the pinned
package set, guest RAM default, network bring-up guard, and
in-guest gcc/cmake capability with network-off denial.
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from hub.engineering import executor, policy, qemu_sandbox as qemu


class QemuProbeTests(unittest.TestCase):
    def test_missing_binary_unavailable(self):
        with mock.patch.dict(os.environ,
                             {"CETI_QEMU_BIN": "/nonexistent/qemu"}):
            probe = qemu.probe_qemu()
        self.assertFalse(probe["available"])
        self.assertIn("not found", probe["reason"])

    def test_guest_hash_tamper_detected(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("vmlinuz-virt", "initramfs-ceti.gz"):
                with open(os.path.join(d, name), "wb") as f:
                    f.write(b"x")
            with open(os.path.join(d, "manifest.json"), "w") as f:
                f.write('{"kernel": {"sha256": "0"},'
                        ' "initramfs": {"sha256": "0"}}')
            status = qemu.guest_status(d)
        self.assertFalse(status["ready"])
        self.assertIn("hash mismatch", status["reason"])

    def test_guest_missing_files_reason(self):
        with tempfile.TemporaryDirectory() as d:
            status = qemu.guest_status(d)
        self.assertFalse(status["ready"])
        self.assertIn("build_qemu_guest", status["reason"])


class AccelSelectionTests(unittest.TestCase):
    def _fake_binary(self, directory, accels):
        path = os.path.join(directory, "qemu-system-x86_64")
        with open(path, "w") as f:
            f.write("#!/bin/sh\necho 'Accelerators supported in "
                    "QEMU binary:'\n")
            for a in accels:
                f.write("echo %s\n" % a)
        os.chmod(path, 0o755)
        return path

    def test_windows_whpx_preferred(self):
        with tempfile.TemporaryDirectory() as d:
            binary = self._fake_binary(d, ["tcg", "whpx"])
            with mock.patch.object(qemu, "_is_windows",
                                   return_value=True):
                self.assertEqual(qemu.detect_accel(binary), "whpx")

    def test_windows_tcg_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            binary = self._fake_binary(d, ["tcg"])
            with mock.patch.object(qemu, "_is_windows",
                                   return_value=True):
                self.assertEqual(qemu.detect_accel(binary), "tcg")

    def test_linux_no_kvm_device_tcg(self):
        with tempfile.TemporaryDirectory() as d:
            binary = self._fake_binary(d, ["tcg", "kvm"])
            with mock.patch.object(qemu, "_is_windows",
                                   return_value=False), \
                    mock.patch.object(os.path, "exists",
                                      return_value=False):
                self.assertEqual(qemu.detect_accel(binary), "tcg")

    def test_windows_binary_search_paths(self):
        with mock.patch.object(qemu, "_is_windows",
                               return_value=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CETI_QEMU_BIN", None)
            with mock.patch.object(
                    qemu.shutil, "which", return_value=None), \
                    mock.patch.object(
                        os.path, "exists",
                        side_effect=lambda p: p.startswith(
                            "C:\\Program Files\\qemu")):
                found = qemu.find_qemu_binary()
        self.assertEqual(found,
                         r"C:\Program Files\qemu\qemu-system-x86_64.exe")


class QemuPolicyTests(unittest.TestCase):
    def test_qemu_label_genuine(self):
        self.assertTrue(policy.isolation_is_genuine("qemu+whpx"))
        self.assertTrue(policy.isolation_is_genuine("qemu+tcg"))
        self.assertTrue(policy.isolation_is_genuine("qemu+kvm"))

    def test_run_python_allowed_under_qemu(self):
        profile = policy.CapabilityProfile()
        decision = policy.authorize(
            "run_python", {"code": "print(1)"}, "job-1",
            profile=profile, isolation="qemu+whpx")
        self.assertTrue(decision.allowed, decision.reason)

    def test_backend_selection_explicit_qemu(self):
        self.assertEqual(executor.selected_backend("qemu"), "qemu")
        self.assertEqual(executor.selected_backend("landlock"),
                         "landlock")

    def test_qemu_backend_fails_closed_without_qemu(self):
        with tempfile.TemporaryDirectory() as ws:
            marker = os.path.join(ws, "marker.txt")
            with mock.patch.dict(os.environ,
                                 {"CETI_QEMU_BIN": "/nonexistent/qemu"}):
                result = executor.run_argv(
                    ["python3", "-c",
                     "open(%r,'w').write('x')" % marker],
                    cwd=ws, backend="qemu", require_isolation=True)
            self.assertFalse(result["ok"])
            self.assertIn("isolation unavailable", result["error"])
            self.assertFalse(os.path.exists(marker))


def _qemu_ready():
    return qemu.probe_qemu()["available"]


@unittest.skipUnless(_qemu_ready(),
                     "qemu + built guest image required")
class GuestArgvTests(unittest.TestCase):
    def test_host_absolute_exe_becomes_bare_name(self):
        # E2E finding: shell_argv resolves /usr/bin/bash on the
        # host; the Alpine guest keeps bash at /bin/bash, so
        # every run_console in QEMU mode failed exec. Host
        # absolute paths must reach the guest as bare names.
        share = "/data/ws/job1/workspace"
        argv = executor._guest_argv(
            ["/usr/bin/bash", "-lc", "gcc -O2 -o hello hello.c"],
            share, share)
        self.assertEqual(argv[0], "bash")
        argv = executor._guest_argv(
            ["/usr/bin/python3", "-m", "pytest"], share, share)
        self.assertEqual(argv[0], "python3")

    def test_workspace_binary_becomes_relative(self):
        share = "/data/ws/job1/workspace"
        argv = executor._guest_argv(
            [share + "/hello"], share, share)
        self.assertEqual(argv[0], "./hello")
        argv = executor._guest_argv(
            [share + "/sub/tool"], share + "/sub", share)
        self.assertEqual(argv[0], "./tool")

    def test_relative_and_bare_names_unchanged(self):
        share = "/data/ws/job1/workspace"
        self.assertEqual(
            executor._guest_argv(["./hello"], share, share)[0],
            "./hello")
        self.assertEqual(
            executor._guest_argv(["gcc", "-O2"], share, share)[0],
            "gcc")


class QemuGuestIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ws = tempfile.mkdtemp(prefix="ceti-qemu-test-")
        with open(os.path.join(cls.ws, "hello.txt"), "w") as f:
            f.write("from host\n")
        cls.guest = qemu.QemuGuest(cls.ws)
        cls.guest.start()

    @classmethod
    def tearDownClass(cls):
        cls.guest.stop()

    def test_boot_measured(self):
        self.assertIsNotNone(self.guest.boot_s)
        self.assertGreater(self.guest.boot_s, 0)

    def test_workspace_read_write(self):
        result = self.guest.run(["/bin/cat", "hello.txt"], timeout=60)
        self.assertTrue(result["ok"], result)
        self.assertIn("from host", result["stdout"])
        result = self.guest.run(
            ["python3", "-c",
             "open('guest.txt','w').write('guest')"], timeout=60)
        self.assertTrue(result["ok"], result)
        with open(os.path.join(self.ws, "guest.txt")) as f:
            self.assertEqual(f.read(), "guest")

    def test_host_paths_do_not_exist(self):
        result = self.guest.run(
            ["/bin/cat", os.path.expanduser("~/MEMORY.md")],
            timeout=60)
        self.assertFalse(result["ok"])
        self.assertNotIn("Mya Memory", result["stdout"])

    def test_network_unreachable(self):
        result = self.guest.run(
            ["python3", "-c",
             "import socket; s=socket.socket(); s.settimeout(5);"
             " s.connect(('1.1.1.1',53)); print('connected')"],
            timeout=60)
        self.assertNotIn("connected", result["stdout"])

    def test_executor_qemu_backend(self):
        result = executor.run_argv(
            ["python3", "-c", "print(2+2)"], cwd=self.ws,
            backend="qemu", require_isolation=True, timeout=120)
        self.assertTrue(result["ok"], result)
        self.assertIn("4", result["stdout"])
        self.assertTrue(result["isolation"].startswith("qemu"))

    def test_guest_gcc_compiles_and_runs(self):
        with open(os.path.join(self.ws, "hello.c"), "w") as f:
            f.write('#include <stdio.h>\n'
                    'int main(void){printf("hi-c\\n");return 0;}\n')
        result = self.guest.run(
            ["gcc", "-O2", "-o", "hello", "hello.c"], timeout=300)
        self.assertTrue(result["ok"], result)
        result = self.guest.run(["./hello"], timeout=60)
        self.assertTrue(result["ok"], result)
        self.assertIn("hi-c", result["stdout"])

    def test_guest_cmake_builds(self):
        proj = os.path.join(self.ws, "cmproj")
        os.makedirs(proj, exist_ok=True)
        with open(os.path.join(proj, "CMakeLists.txt"), "w") as f:
            f.write("cmake_minimum_required(VERSION 3.16)\n"
                    "project(hello C)\n"
                    "add_executable(hello hello.c)\n")
        with open(os.path.join(proj, "hello.c"), "w") as f:
            f.write('#include <stdio.h>\n'
                    'int main(void){printf("hi-cmake\\n");return 0;}\n')
        result = self.guest.run(
            ["cmake", "-S", "cmproj", "-B", "cmbuild"], timeout=300)
        self.assertTrue(result["ok"], result)
        result = self.guest.run(
            ["cmake", "--build", "cmbuild"], timeout=300)
        self.assertTrue(result["ok"], result)
        result = self.guest.run(["./cmbuild/hello"], timeout=60)
        self.assertTrue(result["ok"], result)
        self.assertIn("hi-cmake", result["stdout"])

    def test_guest_network_tools_denied_when_off(self):
        # This guest has no NIC (network off): fetch tools must
        # fail cleanly, never return page content.
        for argv in (["wget", "-qO-", "-T", "10",
                      "https://example.com/"],
                     ["curl", "-s", "-m", "10",
                      "https://example.com/"]):
            result = self.guest.run(argv, timeout=90)
            self.assertFalse(result["ok"], result)
            self.assertNotIn("Example Domain", result["stdout"])


def _load_guest_build():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "scripts", "build_qemu_guest.py")
    spec = importlib.util.spec_from_file_location(
        "build_qemu_guest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ToolchainGuestStaticTests(unittest.TestCase):
    def test_guest_packages_include_toolchain(self):
        build = _load_guest_build()
        for pkg in ("gcc", "g++", "make", "cmake", "binutils",
                    "musl-dev", "pkgconf", "lynx", "wget", "curl",
                    "coreutils", "python3", "git"):
            self.assertIn(pkg, build.GUEST_PACKAGES)
        self.assertIn("etc/shadow", build.STRIPPED_PATHS)

    def test_guest_ram_default_covers_toolchain(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CETI_QEMU_MEM_MB", None)
            guest = qemu.QemuGuest(tempfile.mkdtemp())
            self.assertGreaterEqual(guest.mem_mb, 2048)
        with mock.patch.dict(os.environ,
                             {"CETI_QEMU_MEM_MB": "1024"}):
            guest = qemu.QemuGuest(tempfile.mkdtemp())
            self.assertEqual(guest.mem_mb, 1024)

    def test_guest_init_network_guarded_by_nic(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "scripts", "qemu-guest", "init.sh")
        with open(path) as f:
            init = f.read()
        # Network comes up only when an interface exists (QEMU
        # gave the guest a NIC); the agent still execs last.
        self.assertIn("/sys/class/net/", init)
        self.assertIn("udhcpc", init)
        self.assertTrue(init.rstrip().endswith(
            "exec python3 /usr/local/bin/ceti-guest-agent.py"))


if __name__ == "__main__":
    unittest.main()
