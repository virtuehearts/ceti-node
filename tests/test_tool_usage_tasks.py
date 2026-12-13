"""Tool-usage suite self-checks (no model required).

Proves the suite itself is sound before any model time is
spent: every task's verifier rejects the untouched workspace,
accepts a correct programmatic solution, and the held-out
tests fail on the broken code and pass on the fixed code.
"""
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "benchmarks", "tool-usage"))

import tasks as suite_tasks  # noqa: E402


def _solve(task_id, ws):
    def w(rel, text):
        with open(os.path.join(ws, rel), "w", encoding="utf-8") as f:
            f.write(text)
    if task_id == "t01":
        w("files.txt", "alpha.txt\nbeta.py\ngamma.md\n")
    elif task_id in ("t02", "t12"):
        w("answer.txt", "8471\n")
    elif task_id == "t03":
        w("answer.txt", "store.py:3\n")
    elif task_id == "t04":
        w("hello.txt", "Hello, CETI.\n")
    elif task_id == "t05":
        w("greeting.txt", "Hello, CETI!\n")
    elif task_id == "t06":
        w("answer.txt", "12193\n")
    elif task_id == "t07":
        w("answer.txt", "7\n")
    elif task_id == "t11":
        w("answer.txt", "notes.txt\n")
    elif task_id == "t08":
        w("calc.py", "def add(a, b):\n    return a + b\n")
    elif task_id == "t09":
        w("helper.py", "def count_items(items):\n    return len(items)\n")
    elif task_id == "t10":
        w("make_report.py",
          "with open('report.txt', 'w') as f:\n"
          "    for n in range(1, 6):\n"
          "        f.write(str(n * n) + '\\n')\n")
        subprocess.run([sys.executable, "make_report.py"], cwd=ws,
                       check=True, capture_output=True, timeout=60)
    else:
        raise AssertionError("no solver for %s" % task_id)


def _run_heldout(task, ws, tmp):
    held = os.path.join(tmp, "heldout")
    os.makedirs(held, exist_ok=True)
    for name, code in task["heldout"].items():
        with open(os.path.join(held, name), "w") as f:
            f.write(code)
    env = dict(os.environ)
    env["PYTHONPATH"] = ws
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    suite_tasks.purge_pycache(ws)
    r = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", held],
        capture_output=True, text=True, timeout=120, env=env, cwd=ws)
    return r.returncode


class ToolUsageTaskTest(unittest.TestCase):
    def test_task_fields_and_ids(self):
        ids = [t["id"] for t in suite_tasks.TASKS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 12)
        for t in suite_tasks.TASKS:
            for field in ("id", "name", "level", "objective",
                          "criteria", "setup", "verify",
                          "first_tools", "key_tools"):
                self.assertIn(field, t, "%s missing %s" % (t["id"], field))
            self.assertIn(t["level"], (1, 2))
            self.assertTrue(t["criteria"])
            self.assertIn("receipt", t["criteria"])

    def test_verifiers_reject_unsolved_accept_solved(self):
        for task in suite_tasks.TASKS:
            with tempfile.TemporaryDirectory() as tmp:
                ws = os.path.join(tmp, "ws")
                os.makedirs(ws)
                task["setup"](ws)
                if task.get("post_setup"):
                    task["post_setup"](ws)
                passed, detail = task["verify"](ws)
                self.assertFalse(
                    passed, "%s passes unsolved: %s" % (task["id"], detail))
                _solve(task["id"], ws)
                passed, detail = task["verify"](ws)
                self.assertTrue(
                    passed, "%s fails solved: %s" % (task["id"], detail))

    def test_heldout_fails_broken_passes_fixed(self):
        for task in suite_tasks.TASKS:
            if not task.get("heldout"):
                continue
            with tempfile.TemporaryDirectory() as tmp:
                ws = os.path.join(tmp, "ws")
                os.makedirs(ws)
                task["setup"](ws)
                self.assertNotEqual(
                    _run_heldout(task, ws, tmp), 0,
                    "%s heldout passes on broken code" % task["id"])
                _solve(task["id"], ws)
                self.assertEqual(
                    _run_heldout(task, ws, tmp), 0,
                    "%s heldout fails on fixed code" % task["id"])


if __name__ == "__main__":
    unittest.main()
