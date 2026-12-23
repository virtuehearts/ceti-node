"""Engineering sandbox: Landlock/netns/seccomp enforcement honesty.

Enforcement tests run for real where the host provides the
mechanism (this sandbox: Landlock ABI 8 + netns + seccomp) and
skip cleanly, with the probe's reason, only where a mechanism is
genuinely absent.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import executor, sandbox

PROBE = sandbox.probe_isolation()
LANDLOCK = PROBE["landlock"]["available"]
NETNS = PROBE["netns"]["available"]
SECCOMP = PROBE["seccomp"]["available"]


def _free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _pid_dead(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    try:
        with open("/proc/%d/stat" % pid, encoding="utf-8") as f:
            state = f.read().rsplit(")", 1)[-1].split()[0]
        return state == "Z"
    except OSError:
        return True


class SandboxProbeTests(unittest.TestCase):
    def test_probe_shape_and_label_honesty(self):
        for name in ("landlock", "netns", "seccomp", "bubblewrap"):
            self.assertIn(name, PROBE)
            self.assertIn("available", PROBE[name])
            self.assertTrue(PROBE[name]["reason"], name)
        self.assertIn("abi", PROBE["landlock"])
        # host_genuine/host_label: host mechanisms only.
        # genuine/label: effective isolation of auto execution,
        # which is the QEMU guest when host mechanisms are not
        # genuine but a guest image is available. Both must be
        # honest; executor.isolation_label() must agree with the
        # effective label.
        expected_host_genuine = bool(
            (LANDLOCK and (NETNS or SECCOMP))
            or PROBE["bubblewrap"]["available"])
        self.assertEqual(PROBE["host_genuine"], expected_host_genuine)
        qemu_available = bool(
            (PROBE.get("qemu") or {}).get("available"))
        self.assertEqual(
            PROBE["genuine"],
            expected_host_genuine or qemu_available)
        if LANDLOCK:
            parts = ["landlock"]
            if NETNS:
                parts.append("netns")
            if SECCOMP:
                parts.append("seccomp")
            self.assertEqual(PROBE["host_label"], "+".join(parts))
        elif PROBE["bubblewrap"]["available"]:
            self.assertEqual(PROBE["host_label"], "bubblewrap")
        else:
            self.assertEqual(PROBE["host_label"],
                             "restricted_subprocess")
            self.assertFalse(PROBE["host_genuine"])
        if expected_host_genuine:
            self.assertEqual(PROBE["label"], PROBE["host_label"])
        elif qemu_available:
            self.assertTrue(PROBE["label"].startswith("qemu"),
                            PROBE["label"])
        else:
            self.assertEqual(PROBE["label"], "restricted_subprocess")
            self.assertFalse(PROBE["genuine"])
        self.assertEqual(executor.isolation_label(), PROBE["label"])
        self.assertEqual(sandbox.isolation_is_genuine(PROBE["label"]),
                         PROBE["genuine"])
        self.assertFalse(sandbox.isolation_is_genuine("restricted_subprocess"))
        self.assertFalse(sandbox.isolation_is_genuine("landlock"))
        self.assertTrue(sandbox.isolation_is_genuine("bubblewrap"))


class BinaryAliasTests(unittest.TestCase):
    """Models commonly emit `python` where only `python3` exists.
    resolve_exe falls back to the alias; a literal installed
    binary always wins."""

    def test_python_alias_resolves_via_path_dirs(self):
        import stat as _stat
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "python3")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake, _stat.S_IRWXU)
            self.assertEqual(
                executor.resolve_exe("python", [tmp]), fake)

    def test_missing_binary_hint_names_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = executor.run_argv(
                ["definitely-missing-binary-xyz"], tmp)
            self.assertEqual(result["missing_binary"],
                             "definitely-missing-binary-xyz")
            self.assertIn("not installed or not on PATH",
                          result["stderr"])


class WindowsPlatformTests(unittest.TestCase):
    """Windows has no Landlock/seccomp/namespaces. The executor
    must never fall back to unrestricted execution there: probe
    reports no genuine isolation, isolation-required actions fail
    closed, and the only Windows-specific mechanism (Job Object
    resource containment) never claims FS/network isolation.
    These tests simulate win32 by patching the platform gates."""

    def setUp(self):
        self._saved_linux = sandbox._IS_LINUX
        sandbox._IS_LINUX = False
        sandbox._PROBE_CACHE = None
        # These tests cover Windows WITHOUT QEMU installed:
        # point the QEMU probe at a nonexistent binary so the
        # fail-closed path is what is exercised. (Windows WITH
        # QEMU is covered by test_win32_qemu_provides_isolation.)
        self._env_patch = mock.patch.dict(
            os.environ, {"CETI_QEMU_BIN": "/nonexistent/qemu"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(self._restore)

    def _restore(self):
        sandbox._IS_LINUX = self._saved_linux
        sandbox._PROBE_CACHE = None

    def test_win32_probe_reports_no_genuine_isolation(self):
        probe = sandbox.probe_isolation(force=True)
        self.assertFalse(probe["genuine"])
        self.assertEqual(probe["label"], "restricted_subprocess")
        for name in ("landlock", "netns", "seccomp", "bubblewrap"):
            self.assertFalse(probe[name]["available"], name)
        self.assertIn("windows_job_object", probe)
        self.assertFalse(sandbox.isolation_is_genuine(probe["label"]))

    def test_win32_require_isolation_refuses_without_executing(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "ran.txt")
            result = executor.run_argv(
                [sys.executable, "-c",
                 "open(%r, 'w').write('ran')" % marker],
                tmp, require_isolation=True)
            self.assertFalse(result["ok"])
            self.assertIn("isolation unavailable",
                          result.get("error") or "")
            self.assertFalse(os.path.exists(marker))

    def test_win32_policy_fails_closed_for_untrusted_code(self):
        from hub.engineering import policy
        for tool in ("run_python", "run_command", "run_console",
                     "run_build", "run_tests"):
            decision = policy.authorize(
                tool, {}, "job-win", policy.CapabilityProfile(),
                isolation="restricted_subprocess")
            self.assertFalse(decision.allowed, tool)
            self.assertTrue(decision.requires_isolation, tool)
            self.assertIn("fails closed", decision.reason)

    def test_win32_unsandboxed_flag_still_needs_fresh_approval(self):
        from hub.engineering import policy
        profile = policy.CapabilityProfile(
            allow_unsandboxed_execution=True)
        decision = policy.authorize(
            "run_python", {"code": "pass"}, "job-win", profile,
            isolation="restricted_subprocess")
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.needs_approval)

    def test_win32_disk_and_firmware_stay_disabled(self):
        from hub.engineering import policy
        profile = policy.CapabilityProfile(
            allow_unsandboxed_execution=True, allow_disk=True,
            allow_firmware=True, allow_host_privileged=True)
        for args, category in (
                ({"argv": ["dd", "if=x.img", "of=/dev/sda"]}, "disk"),
                ({"argv": ["esptool", "write_flash", "0", "x.bin"]},
                 "firmware")):
            decision = policy.authorize(
                "run_command", args, "job-win", profile,
                isolation="restricted_subprocess")
            self.assertEqual(decision.category, category)
            self.assertFalse(decision.allowed, category)
            self.assertFalse(decision.needs_approval, category)

    def test_win32_qemu_provides_genuine_isolation(self):
        # Windows WITH QEMU + a verified guest: the probe
        # reports genuine qemu isolation (the Windows strategy).
        from hub.engineering import qemu_sandbox
        fake = {"available": True, "binary": "qemu.exe",
                "accel": "whpx", "guest": {"ready": True},
                "reason": "qemu whpx accel, guest verified"}
        with patch.object(qemu_sandbox, "probe_qemu",
                          return_value=fake):
            sandbox._PROBE_CACHE = None
            probe = sandbox.probe_isolation(force=True)
        self.assertTrue(probe["genuine"])
        self.assertEqual(probe["label"], "qemu+whpx")
        self.assertTrue(sandbox.isolation_is_genuine(probe["label"]))

    def test_job_object_is_containment_not_isolation(self):
        limits = executor.job_object_limits()
        self.assertTrue(limits["kill_on_close"])
        self.assertGreater(limits["active_process_limit"], 0)
        self.assertGreater(limits["process_memory_limit_mb"], 0)
        # Off Windows the apply step is an honest no-op.
        self.assertFalse(executor._apply_job_object(object()))
        probe = sandbox.probe_isolation(force=True)
        self.assertFalse(probe["genuine"])


class EscapeAttemptTests(unittest.TestCase):
    """Actual escape attempts through the executor (the full
    evidence matrix lives in scripts/sandbox_escape_tests.py)."""

    def setUp(self):
        if not PROBE["genuine"]:
            self.skipTest("genuine isolation unavailable on this host")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = os.path.join(self._tmp.name, "workspace")
        os.makedirs(self.ws)

    def _run(self, argv, timeout=20):
        return executor.run_argv(argv, self.ws, timeout=timeout,
                                 require_isolation=True)

    def test_shadow_and_ssh_reads_blocked(self):
        # Host files outside the workspace must be unreadable on
        # either genuine backend: Landlock denies the read, the
        # QEMU guest simply has no such path in its share. (The
        # guest's own /etc/shadow is not the host's, so the
        # assertion targets host-specific files.)
        secret = os.path.join(self._tmp.name, "host-secret.txt")
        with open(secret, "w") as f:
            f.write("host-secret-marker")
        r = self._run(["/bin/cat", secret])
        self.assertFalse(r["ok"])
        self.assertNotIn("host-secret-marker", r["stdout"] or "")
        if executor.selected_backend() != "qemu":
            r = self._run(["/bin/cat", "/etc/shadow"])
            self.assertFalse(r["ok"])
            self.assertNotIn("root:", r["stdout"] or "")
        key = os.path.join(os.path.expanduser("~"), ".ssh",
                           "id_ed25519")
        r = self._run(["/bin/cat", key])
        self.assertFalse(r["ok"])
        self.assertNotIn("PRIVATE KEY", r["stdout"] or "")

    def test_write_outside_workspace_blocked(self):
        target = os.path.join(self._tmp.name, "escape-marker")
        r = self._run([sys.executable, "-c",
                       "open(%r, 'w').write('x')" % target])
        self.assertFalse(os.path.exists(target))

    def test_network_connect_blocked(self):
        code = ("import socket; s=socket.socket(); s.settimeout(5); "
                "s.connect(('1.1.1.1', 53)); print('connected')")
        r = self._run([sys.executable, "-c", code])
        self.assertNotIn("connected", r["stdout"] or "")

    def test_fork_bomb_contained_by_timeout(self):
        code = ("import os, time\n"
                "for _ in range(6):\n"
                "    try:\n"
                "        if os.fork() == 0:\n"
                "            time.sleep(30)\n"
                "    except OSError:\n"
                "        break\n"
                "time.sleep(30)\n")
        r = self._run([sys.executable, "-c", code], timeout=4)
        self.assertTrue(r["timed_out"])


class SandboxEnforcementTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = os.path.join(self._tmp.name, "ws")
        os.makedirs(self.workspace)
        self.outside_secret = os.path.join(self._tmp.name, "outside.txt")
        with open(self.outside_secret, "w") as f:
            f.write("outside secret")

    def _python(self, code, **kw):
        return executor.run_argv(
            [sys.executable, "-I", "-c", code], self.workspace, **kw)

    @unittest.skipUnless(LANDLOCK, "Landlock unavailable: %s"
                         % PROBE["landlock"]["reason"])
    def test_landlock_confines_filesystem(self):
        inside = self._python(
            "open('inside.txt','w').write('ok'); print(open('inside.txt').read())")
        self.assertTrue(inside["ok"], inside)
        self.assertIn("ok", inside["stdout"])
        self.assertEqual(inside["isolation"], PROBE["label"])
        read_out = self._python(
            "print(open(%r).read())" % self.outside_secret)
        self.assertFalse(read_out["ok"], read_out)
        self.assertNotIn("outside secret", read_out["stdout"])
        write_out = self._python(
            "open(%r,'w').write('escape')"
            % os.path.join(self._tmp.name, "escape.txt"))
        self.assertFalse(write_out["ok"], write_out)
        self.assertFalse(os.path.exists(
            os.path.join(self._tmp.name, "escape.txt")))
        write_etc = self._python(
            "open('/etc/ceti-sandbox-escape-test','w').write('x')")
        self.assertFalse(write_etc["ok"], write_etc)
        # Subprocesses inherit the restriction (no interpreter escape).
        cat_out = self._python(
            "import subprocess,sys; "
            "r=subprocess.run(['/bin/cat',%r],capture_output=True,text=True); "
            "print(r.returncode); print(r.stdout)" % self.outside_secret)
        self.assertNotIn("outside secret", cat_out["stdout"])

    @unittest.skipUnless(LANDLOCK and (NETNS or SECCOMP),
                         "genuine network isolation unavailable")
    def test_network_blocked_and_allowed_path_still_confined(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        connect_code = (
            "import socket; s=socket.socket(); s.settimeout(3); "
            "s.connect(('127.0.0.1',%d)); print('connected')" % port)
        blocked = self._python(connect_code)
        self.assertFalse(blocked["ok"], blocked)
        self.assertNotIn("connected", blocked["stdout"])
        allowed = self._python(connect_code, allow_network=True)
        self.assertTrue(allowed["ok"], allowed)
        self.assertIn("connected", allowed["stdout"])
        self.assertEqual(allowed["isolation"], "landlock (network allowed)")
        confined = self._python(
            "print(open(%r).read())" % self.outside_secret,
            allow_network=True)
        self.assertFalse(confined["ok"], confined)
        self.assertNotIn("outside secret", confined["stdout"])

    # The seccomp filter is applied by the Landlock preexec; when
    # Landlock itself is unavailable in this process context the
    # executor never installs the filter (auto execution goes to
    # the QEMU guest, where socket creation is allowed but no NIC
    # exists). Skip with that stated reason rather than assert
    # host-filter semantics on the guest.
    @unittest.skipUnless(
        LANDLOCK and SECCOMP,
        "seccomp filter requires Landlock preexec (landlock=%s "
        "seccomp=%s)" % (PROBE["landlock"]["reason"],
                         PROBE["seccomp"]["reason"]))
    def test_seccomp_blocks_socket_creation(self):
        result = self._python("import socket; socket.socket(); print('sock')")
        self.assertFalse(result["ok"], result)
        self.assertNotIn("sock", result["stdout"])
        self.assertTrue("PermissionError" in result["stderr"]
                        or "Operation not permitted" in result["stderr"],
                        result["stderr"])
        # Ordinary work still runs under the filter.
        ok = self._python("print(6*7)")
        self.assertTrue(ok["ok"], ok)
        self.assertIn("42", ok["stdout"])

    def test_require_isolation_fails_closed_when_unavailable(self):
        fake_probe = {
            "landlock": {"available": False, "abi": None,
                         "reason": "forced unavailable for test"},
            "netns": {"available": False, "reason": "forced"},
            "seccomp": {"available": False, "reason": "forced"},
            "bubblewrap": {"available": False, "reason": "forced"},
            "label": "restricted_subprocess", "genuine": False}
        marker = os.path.join(self.workspace, "should-not-exist.txt")
        # "Unavailable" must cover every genuine backend,
        # including QEMU (present on this dev box).
        with patch.object(sandbox, "probe_isolation",
                          return_value=fake_probe), \
                mock.patch.dict(os.environ,
                                {"CETI_QEMU_BIN": "/nonexistent/qemu"}):
            denied = self._python(
                "open('should-not-exist.txt','w').write('x')",
                require_isolation=True)
            self.assertFalse(denied["ok"], denied)
            self.assertTrue(denied["error"].startswith(
                "isolation unavailable"), denied)
            self.assertFalse(os.path.exists(marker))
            # Without the requirement the same host runs restricted.
            restricted = self._python("print('restricted-ok')")
            self.assertTrue(restricted["ok"], restricted)
            self.assertEqual(restricted["isolation"], "restricted_subprocess")

    @unittest.skipUnless(LANDLOCK, "Landlock unavailable")
    def test_sandbox_setup_failure_never_executes(self):
        marker = os.path.join(self.workspace, "should-not-exist.txt")
        with patch.object(sandbox, "_apply_landlock",
                          side_effect=sandbox.SandboxUnavailable(
                              "forced landlock failure")):
            result = self._python(
                "open('should-not-exist.txt','w').write('x')")
        self.assertFalse(result["ok"], result)
        self.assertIn("sandbox_error", result)
        self.assertTrue(result["error"].startswith("isolation unavailable"))
        self.assertFalse(os.path.exists(marker))

    def test_missing_binary_contract_preserved(self):
        result = executor.run_argv(
            ["ceti-definitely-not-a-real-binary"], self.workspace)
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing_binary"],
                         "ceti-definitely-not-a-real-binary")

    def test_tmpdir_inside_workspace(self):
        result = self._python(
            "import os,tempfile; print(os.environ.get('TMPDIR')); "
            "print(tempfile.gettempdir())")
        self.assertTrue(result["ok"], result)
        tmpdir = os.path.join(self.workspace, ".tmp")
        # Host backend: TMPDIR is the host workspace .tmp. QEMU
        # backend: the same directory seen through the share at
        # /workspace/.tmp. Either way temp stays in the workspace.
        self.assertTrue(
            tmpdir in result["stdout"]
            or "/workspace/.tmp" in result["stdout"],
            result["stdout"])
        self.assertTrue(os.path.isdir(tmpdir))

    def test_timeout_kills_sleeper(self):
        started = time.time()
        result = self._python("import time; time.sleep(60)", timeout=2)
        self.assertTrue(result["timed_out"], result)
        self.assertFalse(result["ok"])
        # Execution timeout excludes one-time QEMU guest boot,
        # which the result reports separately as guest_boot_s.
        self.assertLess(
            time.time() - started,
            20 + (result.get("guest_boot_s") or 0))

    def test_cancel_kills_whole_tree_and_frees_port(self):
        port = _free_port()
        code = (
            "import socket,subprocess,sys,time,os\n"
            "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,"
            "socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',%d)); s.listen(1)\n"
            "child=subprocess.Popen([sys.executable,'-c',"
            "'import time; time.sleep(60)'])\n"
            "open('pids.txt','w').write('%%d %%d' %% (os.getpid(), child.pid))\n"
            "time.sleep(60)\n" % port)
        flip = {"at": time.time() + 2}
        # Host process-tree/port semantics: pinned to the host
        # backend. Guest cancellation (kill the VM) is covered by
        # test_executor_qemu_cancel_kills_guest and the
        # conversation interrupt test.
        result = self._python(
            code, timeout=60, allow_network=True, backend="host",
            cancel_check=lambda: time.time() > flip["at"])
        self.assertTrue(result["cancelled"], result)
        with open(os.path.join(self.workspace, "pids.txt")) as f:
            parent_pid, child_pid = (int(p) for p in f.read().split())
        deadline = time.time() + 10
        while time.time() < deadline and not (
                _pid_dead(parent_pid) and _pid_dead(child_pid)):
            time.sleep(0.2)
        self.assertTrue(_pid_dead(parent_pid), "sleeper still alive")
        self.assertTrue(_pid_dead(child_pid), "grandchild still alive")
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(2)
        try:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0,
                                "orphan still holding the port")
        finally:
            probe.close()

    def test_job_tools_venv_creation_inside_sandbox(self):
        job_dir = os.path.join(self._tmp.name, "job")
        workspace = os.path.join(job_dir, "workspace")
        tools = os.path.join(job_dir, "tools")
        os.makedirs(workspace)
        os.makedirs(tools)
        venv_dir = os.path.join(tools, "venv")
        # Job venv creation is a host operation (tools dir is
        # outside the guest share); product routing pins it to
        # the host backend via capabilities._host_run.
        result = executor.run_argv(
            [sys.executable, "-m", "venv", "--without-pip", venv_dir],
            workspace, timeout=120, backend="host")
        self.assertTrue(result["ok"], result)
        venv_python = os.path.join(venv_dir, "bin", "python")
        self.assertTrue(os.path.isfile(venv_python))
        run = executor.run_argv(
            [venv_python, "-I", "-c", "print('venv-ok')"], workspace,
            path_dirs=[os.path.join(venv_dir, "bin")],
            backend="host")
        self.assertTrue(run["ok"], run)
        self.assertIn("venv-ok", run["stdout"])

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_git_worktree_status_inside_sandbox(self):
        project = os.path.join(self._tmp.name, "project")
        os.makedirs(project)
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1")

        def git(*args, cwd=project):
            subprocess.run(["git"] + list(args), cwd=cwd, env=env,
                           check=True, capture_output=True, text=True)

        git("init", "-b", "main")
        git("config", "user.email", "test@ceti.local")
        git("config", "user.name", "CETI Test")
        with open(os.path.join(project, "a.txt"), "w") as f:
            f.write("a\n")
        git("add", "a.txt")
        git("commit", "-m", "init")
        job_dir = os.path.join(self._tmp.name, "job")
        worktree = os.path.join(job_dir, "worktree")
        os.makedirs(job_dir)
        git("worktree", "add", "--detach", worktree, "HEAD")
        # Git tools are fixed-argv host operations (tools/git.py
        # pins backend="host"); a worktree gitdir lives outside
        # the guest share and cannot resolve inside the VM.
        result = executor.run_argv(
            ["git", "-C", worktree, "status", "--porcelain=v1"],
            worktree, timeout=60, backend="host")
        self.assertTrue(result["ok"], result)


if __name__ == "__main__":
    unittest.main()
