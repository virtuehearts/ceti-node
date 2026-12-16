#!/usr/bin/env python3
"""QEMU guest capability checks (Task 3 evidence runner).

Boots the toolchain guest twice — network OFF (default) and
network ON (policy-permitted slirp) — and verifies:
  - gcc compiles and runs a C program; cmake configures and
    builds a hello project; python3/git/bash present
  - with network OFF: wget/curl/lynx fail cleanly (no fetch)
  - with network ON: wget/curl/lynx fetch https://example.com
  - with network ON: whether the guest can reach a host
    loopback listener via the slirp host alias (10.0.2.2) —
    recorded as evidence for the slirp hardening decision

Usage: python3 scripts/qemu_guest_capability_tests.py [--out PATH]
Writes JSON evidence (default docs/engineering/evidence/
qemu-capability.json) and prints a summary. Exit 0 iff every
capability + denial check passes (the loopback probe is
evidence, not a pass/fail gate here).
"""
import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from hub.engineering import qemu_sandbox as qemu  # noqa: E402

HELLO_C = (
    '#include <stdio.h>\n'
    'int main(void) { printf("hello-ceti\\n"); return 0; }\n')
CMAKE_LISTS = (
    'cmake_minimum_required(VERSION 3.16)\n'
    'project(hello C)\n'
    'add_executable(hello hello.c)\n')
HELLO_CMAKE_C = (
    '#include <stdio.h>\n'
    'int main(void) { printf("hello-cmake\\n"); return 0; }\n')


def check(results, name, ok, evidence):
    results.append({"check": name, "pass": bool(ok),
                    "evidence": str(evidence)[:400]})
    print("%s %-42s %s" % ("PASS" if ok else "FAIL", name,
                           str(evidence)[:110].replace("\n", " ")),
          flush=True)


def preserve_logs(guest, tag):
    """Copy guest serial/qemu logs to the evidence dir before
    stop() deletes the control dir (failure diagnosis)."""
    if not guest.control_dir:
        return
    outdir = os.path.join(REPO, "docs", "engineering", "evidence")
    os.makedirs(outdir, exist_ok=True)
    for name in ("serial.log", "qemu.log"):
        src = os.path.join(guest.control_dir, name)
        if os.path.exists(src):
            dst = os.path.join(outdir, "qemu-%s-%s" % (tag, name))
            try:
                with open(src, "rb") as f, open(dst, "wb") as g:
                    g.write(f.read())
                print("preserved %s -> %s" % (name, dst), flush=True)
            except OSError:
                pass


def host_direct_egress():
    """Can THIS host reach the internet directly (no proxy)?

    Some sandboxes allow egress only through an HTTP proxy;
    QEMU slirp NAT is direct egress from the QEMU process, so
    guest fetches cannot work there no matter how correct the
    guest is. Probing the host attributes a fetch failure to
    the environment vs the guest honestly.
    Returns (ok, evidence).
    """
    try:
        infos = socket.getaddrinfo("example.com", 80,
                                   proto=socket.IPPROTO_TCP)
        ip = infos[0][4][0]
    except Exception as e:
        return False, "host DNS failed: %s" % e
    try:
        sock = socket.create_connection((ip, 80), timeout=8)
        sock.sendall(b"GET / HTTP/1.0\r\nHost: example.com\r\n\r\n")
        data = sock.recv(64)
        sock.close()
        return b"HTTP/" in data, "direct TCP %s:80 -> %r" % (ip, data[:40])
    except Exception as e:
        return False, "direct TCP %s:80 failed: %s" % (ip, e)


def host_listener():
    """A throwaway host loopback listener for the slirp probe.

    The accept window is long (the guest boot + earlier checks
    can take minutes under TCG); a short window would report
    "unreachable" for a listener that simply expired.
    """
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    state = {"connected": False}

    def accept():
        sock.settimeout(1800)
        try:
            conn, _addr = sock.accept()
            state["connected"] = True
            conn.sendall(b"ceti-host-listener\n")
            conn.close()
        except Exception:
            pass
        finally:
            sock.close()

    threading.Thread(target=accept, daemon=True).start()
    return port, state


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default=os.path.join(REPO, "docs", "engineering",
                             "evidence", "qemu-capability.json"))
    args = parser.parse_args()
    probe = qemu.probe_qemu()
    if not probe["available"]:
        print("qemu unavailable:", probe["reason"])
        return 2
    results = []
    meta = {"accel": probe["accel"],
            "guest_dir": probe["guest"]["dir"],
            "manifest": probe["guest"]["manifest"]}
    ws = tempfile.mkdtemp(prefix="ceti-qemu-cap-")
    with open(os.path.join(ws, "hello.c"), "w") as f:
        f.write(HELLO_C)
    os.makedirs(os.path.join(ws, "cmproj"))
    with open(os.path.join(ws, "cmproj", "CMakeLists.txt"), "w") as f:
        f.write(CMAKE_LISTS)
    with open(os.path.join(ws, "cmproj", "hello.c"), "w") as f:
        f.write(HELLO_CMAKE_C)

    # --- network OFF guest -------------------------------------
    guest = qemu.QemuGuest(ws, allow_network=False)
    started = time.time()
    guest.start()
    meta["boot_s_network_off"] = guest.boot_s
    meta["mem_mb"] = guest.mem_mb
    try:
        r = guest.run(["gcc", "--version"], timeout=120)
        check(results, "gcc present", r["ok"] and "gcc" in r["stdout"],
              r["stdout"].splitlines()[0] if r["stdout"] else r["stderr"])
        r = guest.run(["gcc", "-O2", "-o", "hello", "hello.c"],
                      timeout=300)
        check(results, "gcc compiles hello.c", r["ok"],
              r["stderr"] or "exit %s" % r["exit_code"])
        r = guest.run(["./hello"], timeout=60)
        check(results, "compiled C runs",
              r["ok"] and "hello-ceti" in r["stdout"], r["stdout"])
        r = guest.run(["cmake", "-S", "cmproj", "-B", "cmbuild"],
                      timeout=300)
        check(results, "cmake configures", r["ok"],
              (r["stdout"] + r["stderr"])[-200:])
        r = guest.run(["cmake", "--build", "cmbuild"], timeout=300)
        check(results, "cmake builds", r["ok"],
              (r["stdout"] + r["stderr"])[-200:])
        r = guest.run(["./cmbuild/hello"], timeout=60)
        check(results, "cmake binary runs",
              r["ok"] and "hello-cmake" in r["stdout"], r["stdout"])
        for tool, argv, needle in (
                ("python3", ["python3", "-c", "print(6*7)"], "42"),
                ("git", ["git", "--version"], "git version"),
                ("bash", ["bash", "-c", "echo bash-ok"], "bash-ok"),
                ("make", ["make", "--version"], "GNU Make"),
                ("g++", ["g++", "--version"], "g++")):
            r = guest.run(argv, timeout=120)
            check(results, "%s works" % tool,
                  r["ok"] and needle in r["stdout"], r["stdout"][:80])
        for tool, argv in (
                ("wget", ["wget", "-qO-", "-T", "10",
                          "https://example.com/"]),
                ("curl", ["curl", "-s", "-m", "10",
                          "https://example.com/"]),
                ("lynx", ["lynx", "-dump", "-connect_timeout=10",
                          "https://example.com/"])):
            r = guest.run(argv, timeout=90)
            denied = (not r["ok"]) and \
                "Example Domain" not in (r["stdout"] or "")
            check(results, "%s denied (network off)" % tool, denied,
                  "exit %s: %s" % (r["exit_code"],
                                    (r["stderr"] or r["stdout"])[:120]))
    except Exception:
        preserve_logs(guest, "capability-off-failure")
        raise
    finally:
        guest.stop()

    # --- network ON guest --------------------------------------
    egress_ok, egress_evidence = host_direct_egress()
    meta["host_direct_egress"] = egress_ok
    meta["host_direct_egress_evidence"] = egress_evidence
    print("INFO host direct egress: %s (%s)"
          % (egress_ok, egress_evidence), flush=True)
    port, state = host_listener()
    guest = qemu.QemuGuest(ws, allow_network=True)
    guest.start()
    meta["boot_s_network_on"] = guest.boot_s
    try:
        r = guest.run(["ip", "addr"], timeout=60)
        check(results, "guest interface configured",
              "10.0.2." in r["stdout"], r["stdout"][:160])
        r = guest.run(["ping", "-c", "2", "-W", "3", "10.0.2.2"],
                      timeout=60)
        check(results, "slirp gateway reachable",
              r["ok"] and "0% packet loss" in r["stdout"],
              r["stdout"][-160:])
        r = guest.run(["cat", "/etc/resolv.conf"], timeout=60)
        check(results, "guest resolver configured",
              "nameserver" in r["stdout"], r["stdout"][:120])
        for tool, argv in (
                ("wget", ["wget", "-qO-", "-T", "20",
                          "https://example.com/"]),
                ("curl", ["curl", "-s", "-m", "20",
                          "https://example.com/"]),
                ("lynx", ["lynx", "-dump", "-connect_timeout=20",
                          "https://example.com/"])):
            r = guest.run(argv, timeout=120)
            fetched = r["ok"] and "Example Domain" in r["stdout"]
            if fetched:
                check(results, "%s fetches (network on)" % tool,
                      True, "exit %s" % r["exit_code"])
            elif not egress_ok:
                # The guest stack is verified above; this host
                # blocks direct egress, so slirp NAT cannot
                # reach the internet here. Recorded distinctly,
                # never as a pass.
                results.append({
                    "check": "%s fetches (network on)" % tool,
                    "pass": None,
                    "evidence": "environment-blocked: host direct "
                                "egress unavailable (%s); guest "
                                "exit %s" % (egress_evidence,
                                             r["exit_code"])})
                print("ENV  %-42s host egress blocked"
                      % ("%s fetches (network on)" % tool),
                      flush=True)
            else:
                check(results, "%s fetches (network on)" % tool,
                      False,
                      "exit %s: %s" % (r["exit_code"],
                                        (r["stdout"] or r["stderr"])[:120]))
        r = guest.run(
            ["python3", "-c",
             "import socket; s=socket.socket(); s.settimeout(15);"
             " s.connect(('10.0.2.2', %d));"
             " print(s.recv(64).decode())" % port],
            timeout=120)
        reached = "ceti-host-listener" in (r["stdout"] or "") \
            or state["connected"]
        meta["slirp_host_loopback_reachable"] = bool(reached)
        # With restrict=on the guest must NOT reach host
        # loopback services through the slirp host alias.
        check(results, "host loopback unreachable (restrict=on)",
              not reached,
              "guest reached host listener: %s" % reached)
    except Exception:
        preserve_logs(guest, "capability-on-failure")
        raise
    finally:
        guest.stop()

    passed = sum(1 for r in results if r["pass"])
    failed = sum(1 for r in results if r["pass"] is False)
    env_blocked = sum(1 for r in results if r["pass"] is None)
    payload = {"meta": meta, "results": results,
               "passed": passed, "failed": failed,
               "environment_blocked": env_blocked,
               "total": len(results),
               "wall_s": round(time.time() - started, 1)}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(payload, f, indent=2)
    print("\n%d/%d capability checks pass, %d failed, "
          "%d environment-blocked; evidence: %s"
          % (passed, len(results), failed, env_blocked, args.out))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
