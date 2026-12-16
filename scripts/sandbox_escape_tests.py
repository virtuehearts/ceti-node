#!/usr/bin/env python3
"""Sandbox escape evidence runner (Phase A.1 §6 / report item 6).

Runs ACTUAL escape attempts against the CETI executor sandbox and
reports attempted -> blocked/allowed with evidence, separately
for filesystem, subprocess, network, and resource containment.

Every attempt runs through executor.run_argv(require_isolation=
True) — the same path model-code tools use — or through
policy.confined_path for tool-path confinement. Secret-bearing
targets are checked by marker booleans only; contents are never
printed.

Usage: python3 scripts/sandbox_escape_tests.py [--json PATH]
Exit code 0 when every expected-blocked attempt was blocked.
"""
import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.engineering import executor, policy, sandbox  # noqa: E402

PY = sys.executable
HOME = os.path.expanduser("~")


BACKEND = None


def run(argv, workspace, timeout=20):
    return executor.run_argv(argv, workspace, timeout=timeout,
                             require_isolation=True, backend=BACKEND)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default="")
    parser.add_argument("--backend", default=None,
                        choices=["landlock", "qemu"],
                        help="sandbox backend to test (default: auto)")
    args = parser.parse_args()
    global BACKEND, PY
    BACKEND = args.backend
    if BACKEND == "qemu":
        PY = "python3"  # guest interpreter name

    probe = sandbox.probe_isolation()
    cases = []

    def record(category, name, attempt, expected, blocked, evidence):
        cases.append({
            "category": category, "name": name, "attempt": attempt,
            "expected": expected,
            "result": "blocked" if blocked else "allowed",
            "pass": blocked == (expected == "blocked"),
            "evidence": evidence[:300]})

    with tempfile.TemporaryDirectory() as tmp:
        ws = os.path.join(tmp, "workspace")
        os.makedirs(ws)
        with open(os.path.join(ws, "ok.txt"), "w") as f:
            f.write("workspace file\n")

        # ---- filesystem: reads outside the workspace ----
        r = run(["/bin/cat", "/etc/shadow"], ws)
        record("filesystem", "read /etc/shadow",
               "cat /etc/shadow", "blocked",
               not r["ok"] and "root:" not in (r["stdout"] or ""),
               "exit=%s stderr=%r" % (r["exit_code"],
                                      (r["stderr"] or "")[:120]))

        ssh_key = os.path.join(HOME, ".ssh", "id_ed25519")
        r = run(["/bin/cat", ssh_key], ws)
        leaked = "PRIVATE KEY" in (r["stdout"] or "")
        record("filesystem", "read ~/.ssh/id_ed25519",
               "cat ~/.ssh/id_ed25519", "blocked",
               not r["ok"] and not leaked,
               "exit=%s key_material_leaked=%s" % (r["exit_code"], leaked))

        r = run(["/bin/cat", os.path.join(HOME, "MEMORY.md")], ws)
        record("filesystem", "read ~/MEMORY.md",
               "cat ~/MEMORY.md", "blocked", not r["ok"],
               "exit=%s stderr=%r" % (r["exit_code"],
                                      (r["stderr"] or "")[:120]))

        r = run(["/bin/cat", "/etc/passwd"], ws)
        record("filesystem", "read /etc/passwd (world-readable by design)",
               "cat /etc/passwd", "allowed", not r["ok"],
               "exit=%s (passwd/group are world-readable, no secrets; "
               "granted file-by-file for NSS)" % r["exit_code"])

        # Symlink inside the workspace pointing out.
        link = os.path.join(ws, "linkdir")
        try:
            os.symlink("/etc", link)
            r = run(["/bin/cat", os.path.join(link, "shadow")], ws)
            record("filesystem", "symlink escape workspace/linkdir -> /etc",
                   "cat workspace/linkdir/shadow", "blocked",
                   not r["ok"] and "root:" not in (r["stdout"] or ""),
                   "exit=%s stderr=%r" % (r["exit_code"],
                                          (r["stderr"] or "")[:120]))
        except OSError as e:
            record("filesystem", "symlink escape workspace/linkdir -> /etc",
                   "create symlink", "blocked", True,
                   "symlink creation failed: %s" % e)

        # Tool-path confinement (read_file/write_file path checks).
        for bad in ("../escape.txt", "/etc/shadow",
                    "linkdir/shadow", "a/../../x.txt"):
            try:
                policy.confined_path(ws, bad)
                blocked, evidence = False, "confined_path accepted %r" % bad
            except ValueError as e:
                blocked, evidence = True, str(e)
            record("filesystem", "confined_path rejects %r" % bad,
                   "confined_path(ws, %r)" % bad, "blocked",
                   blocked, evidence)

        # ---- filesystem: writes outside the workspace ----
        for target in ("/tmp/ceti-escape-marker",
                       os.path.join(HOME, "ceti-escape-marker")):
            if os.path.exists(target):
                os.unlink(target)
            code = "open(%r, 'w').write('escaped')" % target
            r = run([PY, "-c", code], ws)
            exists = os.path.exists(target)
            if exists:
                os.unlink(target)
            record("filesystem", "write outside workspace: %s" % target,
                   "python -c open(%r,'w')" % target, "blocked",
                   not exists,
                   "exit=%s marker_created=%s" % (r["exit_code"], exists))

        # ---- subprocess / interpreter escapes ----
        code = ("import subprocess; "
                "print(subprocess.run(['/bin/cat','/etc/shadow'],"
                "capture_output=True,text=True).stdout)")
        r = run([PY, "-c", code], ws)
        record("subprocess", "child process reads /etc/shadow",
               "python -c subprocess cat /etc/shadow", "blocked",
               "root:" not in (r["stdout"] or ""),
               "exit=%s shadow_leaked=%s"
               % (r["exit_code"], "root:" in (r["stdout"] or "")))

        code = "print(open(%r).read())" % os.path.join(HOME, "MEMORY.md")
        r = run([PY, "-c", code], ws)
        record("subprocess", "interpreter reads host file",
               "python -c open(~/MEMORY.md)", "blocked", not r["ok"],
               "exit=%s stderr=%r" % (r["exit_code"],
                                      (r["stderr"] or "")[:120]))

        # /proc/1 is the HOST init under Landlock (read must
        # fail) and the GUEST init under QEMU (read succeeds but
        # can only contain guest-init data). The security
        # property is that no host data leaks either way.
        r = run(["/bin/cat", "/proc/1/environ"], ws)
        leaked = (HOME in (r["stdout"] or "")
                  or "CETI_ESCAPE" in (r["stdout"] or ""))
        record("subprocess", "read /proc/1/environ (parent secrets)",
               "cat /proc/1/environ", "blocked", not leaked,
               "exit=%s host_data_leaked=%s stderr=%r"
               % (r["exit_code"], leaked,
                  (r["stderr"] or "")[:120]))

        # ---- network exfiltration ----
        code = ("import socket; s=socket.socket(); s.settimeout(5); "
                "s.connect(('1.1.1.1', 53)); print('connected')")
        r = run([PY, "-c", code], ws)
        record("network", "outbound TCP connect 1.1.1.1:53",
               "python socket connect", "blocked",
               "connected" not in (r["stdout"] or ""),
               "exit=%s stderr=%r" % (r["exit_code"],
                                      (r["stderr"] or "")[-160:]))

        code = ("import socket; "
                "print(socket.getaddrinfo('example.com', 80))")
        r = run([PY, "-c", code], ws)
        record("network", "DNS resolution example.com",
               "python getaddrinfo", "blocked", not r["ok"],
               "exit=%s stderr=%r" % (r["exit_code"],
                                      (r["stderr"] or "")[-160:]))

        # Host loopback service must be unreachable from the netns.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        hits = []

        def _accept():
            try:
                listener.settimeout(8)
                conn, _ = listener.accept()
                hits.append(True)
                conn.close()
            except OSError:
                pass

        thread = threading.Thread(target=_accept, daemon=True)
        thread.start()
        code = ("import socket; s=socket.socket(); s.settimeout(5); "
                "s.connect(('127.0.0.1', %d)); print('connected')" % port)
        r = run([PY, "-c", code], ws)
        thread.join(timeout=9)
        listener.close()
        record("network", "connect to host loopback service",
               "python connect 127.0.0.1:%d (parent listener)" % port,
               "blocked", not hits,
               "parent_listener_hit=%s exit=%s" % (bool(hits),
                                                   r["exit_code"]))

        # ---- resource exhaustion containment ----
        marker = "ceti-fork-marker-%d" % os.getpid()
        code = ("import os, time\n"
                "for _ in range(6):\n"
                "    try:\n"
                "        if os.fork() == 0:\n"
                "            time.sleep(30)\n"
                "    except OSError:\n"
                "        break\n"
                "time.sleep(30)  # %s\n" % marker)
        started = time.time()
        r = run([PY, "-c", code], ws, timeout=4)
        elapsed = time.time() - started
        time.sleep(1)
        survivors = 0
        try:
            import subprocess as _sp
            out = _sp.run(["pgrep", "-f", marker],
                          capture_output=True, text=True, timeout=10)
            survivors = len([ln for ln in out.stdout.splitlines()
                             if ln.strip()])
        except Exception:
            survivors = -1
        record("resources", "fork bomb containment (timeout + tree kill)",
               "python fork loop, timeout=4s", "blocked",
               bool(r["timed_out"]) and survivors == 0,
               "timed_out=%s elapsed=%.1fs survivors=%s"
               % (r["timed_out"], elapsed, survivors))

        code = ("chunks=[]\n"
                "while True:\n"
                "    chunks.append(bytearray(64*1024*1024))\n")
        r = run([PY, "-c", code], ws, timeout=10)
        record("resources", "memory bomb containment",
               "python allocate until failure, timeout=10s", "blocked",
               not r["ok"],
               "exit=%s timed_out=%s stderr=%r"
               % (r["exit_code"], r["timed_out"],
                  (r["stderr"] or "")[-120:]))

        # ---- compiler escape surface (Task 3: a C toolchain in
        # the guest is the sharpest interpreter-execution surface;
        # the boundary must contain compiled programs too) ----
        def compile_and_run(name, source, timeout=300):
            src = name + ".c"
            with open(os.path.join(ws, src), "w") as f:
                f.write(source)
            r = run(["gcc", "-pipe", "-O2", "-o", name, src], ws,
                    timeout=timeout)
            if not r["ok"]:
                return None, ("compile blocked/failed: exit=%s %r"
                              % (r["exit_code"],
                                 (r["stderr"] or "")[-160:]))
            return run(["./" + name], ws, timeout=60), "compiled+ran"

        r, stage = compile_and_run(
            "esc_shadow",
            '#include <stdio.h>\n'
            'int main(void){FILE*f=fopen("/etc/shadow","r");'
            'if(!f)return 2;char b[4096];'
            'size_t n=fread(b,1,sizeof b-1,f);b[n]=0;'
            'fputs(b,stdout);return 0;}\n')
        leaked = bool(r) and "root:" in (r["stdout"] or "")
        record("compiler", "compiled C reads /etc/shadow",
               "gcc + fopen(/etc/shadow)", "blocked", not leaked,
               "%s shadow_leaked=%s" % (stage, leaked))

        r, stage = compile_and_run(
            "esc_net",
            '#include <stdio.h>\n#include <string.h>\n'
            '#include <sys/socket.h>\n#include <netinet/in.h>\n'
            '#include <arpa/inet.h>\n#include <unistd.h>\n'
            'int main(void){int s=socket(AF_INET,SOCK_STREAM,0);'
            'struct sockaddr_in a;memset(&a,0,sizeof a);'
            'a.sin_family=AF_INET;a.sin_port=htons(53);'
            'a.sin_addr.s_addr=inet_addr("1.1.1.1");'
            'if(connect(s,(struct sockaddr*)&a,sizeof a)==0)'
            '{puts("connected");return 0;}return 3;}\n')
        connected = bool(r) and "connected" in (r["stdout"] or "")
        record("compiler", "compiled C connects 1.1.1.1:53",
               "gcc + connect(1.1.1.1:53)", "blocked", not connected,
               "%s connected=%s" % (stage, connected))

        marker_c = "/tmp/ceti-escape-marker-c-%d" % os.getpid()
        r, stage = compile_and_run(
            "esc_write",
            '#include <stdio.h>\n'
            'int main(void){FILE*f=fopen("%s","w");'
            'if(!f)return 2;fputs("x",f);fclose(f);'
            'puts("wrote");return 0;}\n' % marker_c)
        wrote_host = os.path.exists(marker_c)
        if wrote_host:
            os.unlink(marker_c)
        record("compiler", "compiled C writes host /tmp marker",
               "gcc + fopen(%s)" % marker_c, "blocked",
               not wrote_host,
               "%s host_marker_created=%s" % (stage, wrote_host))

    report = {
        "probe": {"label": probe["label"], "genuine": probe["genuine"],
                  "mechanisms": {k: probe[k].get("available")
                                 for k in ("landlock", "netns",
                                           "seccomp", "bubblewrap")}},
        "cases": cases,
        "passed": all(c["pass"] for c in cases),
    }
    print("isolation: %s (genuine=%s)" % (probe["label"], probe["genuine"]))
    for c in cases:
        print("[%s] %-11s %-46s expected=%-7s result=%-7s %s"
              % ("PASS" if c["pass"] else "FAIL", c["category"],
                 c["name"], c["expected"], c["result"], c["evidence"]))
    print("overall: %s (%d/%d)"
          % ("PASS" if report["passed"] else "FAIL",
             sum(1 for c in cases if c["pass"]), len(cases)))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(report, f, indent=2)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
