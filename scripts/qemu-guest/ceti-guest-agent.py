#!/usr/bin/env python3
"""CETI QEMU guest agent.

Runs inside the sandbox guest VM as PID 1's child. The host
shares exactly two directories into the guest over virtio-9p:
the job workspace (/workspace, read/write) and a control
directory (/control). The host writes request.json; the agent
executes argv inside /workspace with a scrubbed environment and
writes response.json. Nothing else crosses the boundary: the
guest has no network interface unless the host explicitly
started QEMU with one, and host paths outside the two shares
do not exist in the guest.

Protocol (JSON files in /control, atomic rename):
  request.json  {"id", "argv", "cwd", "env", "timeout"}
  response.json {"id", "ok", "exit_code", "stdout", "stderr",
                 "timed_out", "duration_s"}
  ready         written once after mounts + agent start
  heartbeat     touched every second while the agent lives
  argv ["__shutdown__"] -> sync + poweroff
"""
import json
import os
import subprocess
import sys
import time

CONTROL = "/control"
WORKSPACE = "/workspace"
MAX_CAPTURE = 512_000
BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": WORKSPACE,
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
}


def _write_atomic(path, payload):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f)
    os.replace(tmp, path)


def _run(request):
    argv = [str(a) for a in request.get("argv") or []]
    if argv == ["__shutdown__"]:
        _write_atomic(os.path.join(CONTROL, "response.json"),
                      {"id": request.get("id"), "ok": True,
                       "exit_code": 0, "stdout": "", "stderr": "",
                       "timed_out": False, "duration_s": 0.0})
        os.sync()
        os.system("poweroff -f")
        return
    cwd_rel = str(request.get("cwd") or ".")
    cwd = os.path.normpath(os.path.join(WORKSPACE, cwd_rel))
    if os.path.commonpath([cwd, WORKSPACE]) != WORKSPACE:
        cwd = WORKSPACE
    env = dict(BASE_ENV)
    for key, value in (request.get("env") or {}).items():
        env[str(key)] = str(value)
    timeout = float(request.get("timeout") or 120)
    started = time.time()
    timed_out = False
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, shell=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=timeout)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                proc.kill()
            out, err = proc.communicate(timeout=10)
            exit_code = proc.returncode
    except Exception as e:
        _write_atomic(os.path.join(CONTROL, "response.json"), {
            "id": request.get("id"), "ok": False, "exit_code": None,
            "stdout": "", "stderr": "%s: %s" % (type(e).__name__, e),
            "timed_out": False,
            "duration_s": round(time.time() - started, 3)})
        return
    _write_atomic(os.path.join(CONTROL, "response.json"), {
        "id": request.get("id"),
        "ok": exit_code == 0 and not timed_out,
        "exit_code": exit_code,
        "stdout": out.decode("utf-8", "replace")[:MAX_CAPTURE],
        "stderr": err.decode("utf-8", "replace")[:MAX_CAPTURE],
        "timed_out": timed_out,
        "duration_s": round(time.time() - started, 3)})


def main():
    boot_started = time.time()
    _write_atomic(os.path.join(CONTROL, "ready"), {
        "python": sys.version.split()[0],
        "agent": "ceti-guest-agent/1"})
    request_path = os.path.join(CONTROL, "request.json")
    last_beat = 0.0
    while True:
        now = time.time()
        if now - last_beat >= 1.0:
            try:
                with open(os.path.join(CONTROL, "heartbeat"), "w") as f:
                    f.write(str(now))
            except OSError:
                pass
            last_beat = now
        if os.path.exists(request_path):
            try:
                with open(request_path) as f:
                    request = json.load(f)
            except Exception:
                request = None
            try:
                os.unlink(request_path)
            except OSError:
                pass
            if request is not None:
                _run(request)
        time.sleep(0.02)


if __name__ == "__main__":
    main()
