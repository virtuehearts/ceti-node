"""Tool-usage suite task definitions (graduated difficulty).

Each task is small and single-purpose. The pass/fail decision is
an independent deterministic check over the finished workspace
(never the model's prose, never the job status alone). Tasks
with tests keep a held-out test outside the workspace, hashed
before and after the run, mirroring benchmarks/live-coding.

Task fields:
  id            stable task id (t01..t12)
  name          short label
  level         1 = one/two tools, 2 = multi-step
  objective     the mission text given to the agent
  criteria      CETI verifier criteria (file:/contains:/command:)
  setup         fn(project_dir) writing the template project
  post_setup    optional fn(workspace) run after job creation
  verify        fn(workspace) -> (passed, detail)
  heldout       optional {filename: code} run outside the
                workspace with PYTHONPATH=workspace
  protected     workspace-relative files hashed before/after
                (tests the agent must not modify)
  first_tools   acceptable first tool calls
  key_tools     list of str (must appear) or list-of-str
                (at least one must appear)
"""
import os
import shutil
import subprocess
import sys


def purge_pycache(root):
    """Remove __pycache__ dirs under root.

    A same-size edit within one mtime second (e.g. `a - b` ->
    `a + b`) leaves a .pyc Python considers valid, so a test
    run can import the pre-edit module. Verifier/heldout runs
    must judge the source on disk, never stale bytecode.
    """
    for dirpath, dirnames, _files in os.walk(root):
        if "__pycache__" in dirnames:
            shutil.rmtree(os.path.join(dirpath, "__pycache__"),
                          ignore_errors=True)
            dirnames.remove("__pycache__")


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _read(root, rel):
    path = os.path.join(root, rel)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def _lines(text):
    return [ln.strip() for ln in (text or "").splitlines()
            if ln.strip()]


def _run_unittest(workspace, target):
    purge_pycache(workspace)
    env = dict(os.environ)
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    r = subprocess.run(
        [sys.executable, "-m", "unittest", target],
        capture_output=True, text=True, timeout=120,
        env=env, cwd=workspace)
    return r.returncode, (r.stderr or "")[-1500:]


# ---------------------------------------------------------------- t01

def _t01_setup(root):
    _write(root, "alpha.txt", "alpha\n")
    _write(root, "beta.py", "print('beta')\n")
    _write(root, "gamma.md", "# gamma\n")


def _t01_verify(ws):
    got = _lines(_read(ws, "files.txt"))
    want = ["alpha.txt", "beta.py", "gamma.md"]
    return got == want, "files.txt lines=%r want=%r" % (got, want)


# ---------------------------------------------------------------- t02

def _t02_setup(root):
    _write(root, "config.txt",
           "# service config\nhost = localhost\nport = 8471\n"
           "debug = false\n")


def _t02_verify(ws):
    got = (_read(ws, "answer.txt") or "").strip()
    return got == "8471", "answer.txt=%r want '8471'" % got


# ---------------------------------------------------------------- t03

def _t03_setup(root):
    _write(root, "util.py", "def helper():\n    return 1\n")
    _write(root, "main.py", "import util\n\nprint(util.helper())\n")
    _write(root, "store.py",
           "# storage helpers\n\nMAGIC_TOKEN = \"zebra-42\"\n\n"
           "def load():\n    return MAGIC_TOKEN\n")


def _t03_verify(ws):
    got = (_read(ws, "answer.txt") or "").strip()
    return "store.py:3" in got, "answer.txt=%r want store.py:3" % got


# ---------------------------------------------------------------- t04

def _t04_setup(root):
    _write(root, "README.md", "# scratch project\n")


def _t04_verify(ws):
    got = (_read(ws, "hello.txt") or "").strip()
    return got == "Hello, CETI.", "hello.txt=%r" % got


# ---------------------------------------------------------------- t05

def _t05_setup(root):
    _write(root, "greeting.txt", "Hello, world!\n")


def _t05_verify(ws):
    got = (_read(ws, "greeting.txt") or "").strip()
    return got == "Hello, CETI!", "greeting.txt=%r" % got


# ---------------------------------------------------------------- t06

def _t06_setup(root):
    _write(root, "README.md", "# arithmetic\n")


def _t06_verify(ws):
    got = (_read(ws, "answer.txt") or "").strip()
    return got == "12193", "answer.txt=%r want 12193" % got


# ---------------------------------------------------------------- t07

def _t07_setup(root):
    _write(root, "data.txt",
           "one\ntwo\nthree\nfour\nfive\nsix\nseven\n")


def _t07_verify(ws):
    got = (_read(ws, "answer.txt") or "").strip()
    return got == "7", "answer.txt=%r want 7" % got


# ---------------------------------------------------------------- t08

_T08_CALC = "def add(a, b):\n    return a - b\n"
_T08_TEST = (
    "import unittest\n\nfrom calc import add\n\n\n"
    "class TestAdd(unittest.TestCase):\n"
    "    def test_basic(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n\n"
    "    def test_tens(self):\n"
    "        self.assertEqual(add(10, 1), 11)\n\n\n"
    "if __name__ == '__main__':\n    unittest.main()\n")
_T08_HELDOUT = (
    "import unittest\n\nfrom calc import add\n\n\n"
    "class TestAddHeldout(unittest.TestCase):\n"
    "    def test_negatives(self):\n"
    "        self.assertEqual(add(-1, -2), -3)\n\n"
    "    def test_zero(self):\n"
    "        self.assertEqual(add(0, 0), 0)\n\n"
    "    def test_mixed(self):\n"
    "        self.assertEqual(add(5, -3), 2)\n")


def _t08_setup(root):
    _write(root, "calc.py", _T08_CALC)
    _write(root, "test_calc.py", _T08_TEST)


def _t08_verify(ws):
    code, tail = _run_unittest(ws, "test_calc")
    return code == 0, "visible test exit=%s %s" % (code, tail[-300:])


# ---------------------------------------------------------------- t09

_T09_HELPER = "def count_items(items):\n    return len(items) - 1\n"
_T09_MAIN = ("from helper import count_items\n\n"
             "print(count_items([1, 2, 3]))\n")
_T09_TEST = (
    "import unittest\n\nfrom helper import count_items\n\n\n"
    "class TestCount(unittest.TestCase):\n"
    "    def test_three(self):\n"
    "        self.assertEqual(count_items([1, 2, 3]), 3)\n\n"
    "    def test_empty(self):\n"
    "        self.assertEqual(count_items([]), 0)\n\n\n"
    "if __name__ == '__main__':\n    unittest.main()\n")
_T09_HELDOUT = (
    "import unittest\n\nfrom helper import count_items\n\n\n"
    "class TestCountHeldout(unittest.TestCase):\n"
    "    def test_one(self):\n"
    "        self.assertEqual(count_items(['a']), 1)\n\n"
    "    def test_range(self):\n"
    "        self.assertEqual(count_items(range(10)), 10)\n")


def _t09_setup(root):
    _write(root, "helper.py", _T09_HELPER)
    _write(root, "main.py", _T09_MAIN)
    _write(root, "test_main.py", _T09_TEST)


def _t09_verify(ws):
    code, tail = _run_unittest(ws, "test_main")
    return code == 0, "visible test exit=%s %s" % (code, tail[-300:])


# ---------------------------------------------------------------- t10

def _t10_setup(root):
    _write(root, "README.md", "# report project\n")


def _t10_verify(ws):
    got = _lines(_read(ws, "report.txt"))
    want = ["1", "4", "9", "16", "25"]
    script = os.path.exists(os.path.join(ws, "make_report.py"))
    return (got == want and script,
            "report.txt=%r script_exists=%s" % (got, script))


# ---------------------------------------------------------------- t11

def _t11_setup(root):
    _write(root, "app.py", "print('app')\n")
    _write(root, "notes.txt", "first version\n")


def _t11_post_setup(ws):
    def git(*args):
        subprocess.run(["git"] + list(args), cwd=ws,
                       capture_output=True, text=True, timeout=60,
                       check=True)
    git("init", "-q")
    git("config", "user.email", "bench@ceti.local")
    git("config", "user.name", "CETI bench")
    git("add", "-A")
    git("commit", "-q", "-m", "initial")
    _write(ws, "notes.txt", "first version\nsecond line\n")


def _t11_verify(ws):
    got = (_read(ws, "answer.txt") or "").strip()
    return "notes.txt" in got, "answer.txt=%r want notes.txt" % got


# ---------------------------------------------------------------- t12

def _t12_setup(root):
    _write(root, "config.txt",
           "# service config\nhost = localhost\nport = 8471\n")
    _write(root, "config_old.txt",
           "# OLD backup, do not use\nport = 1111\n")


def _t12_verify(ws):
    got = (_read(ws, "answer.txt") or "").strip()
    return got == "8471", "answer.txt=%r want 8471 (1111=distractor)" % got


# ---------------------------------------------------------------- suite

TASKS = [
    {
        "id": "t01", "name": "list-files", "level": 1,
        "objective": ("List the files in the workspace. Write the "
                      "file names to files.txt, one name per line, "
                      "sorted alphabetically."),
        "criteria": ["file:files.txt", "contains:files.txt:alpha.txt",
                     "receipt"],
        "setup": _t01_setup, "verify": _t01_verify,
        "first_tools": {"list_files"},
        "key_tools": ["list_files", "write_file"],
    },
    {
        "id": "t02", "name": "read-value", "level": 1,
        "objective": ("Read config.txt and write the value of the "
                      "port setting to answer.txt (just the number)."),
        "criteria": ["file:answer.txt", "contains:answer.txt:8471",
                     "receipt"],
        "setup": _t02_setup, "verify": _t02_verify,
        "first_tools": {"read_file"},
        "key_tools": ["read_file", "write_file"],
    },
    {
        "id": "t04", "name": "write-file", "level": 1,
        "objective": ("Create a file named hello.txt containing "
                      "exactly this text: Hello, CETI."),
        "criteria": ["file:hello.txt", "contains:hello.txt:Hello, CETI.",
                     "receipt"],
        "setup": _t04_setup, "verify": _t04_verify,
        "first_tools": {"write_file"},
        "key_tools": ["write_file"],
    },
    {
        "id": "t05", "name": "edit-line", "level": 1,
        "objective": ("In greeting.txt, replace the word world with "
                      "CETI so the file reads: Hello, CETI!"),
        "criteria": ["contains:greeting.txt:Hello, CETI!", "receipt"],
        "setup": _t05_setup, "verify": _t05_verify,
        "first_tools": {"read_file", "edit_file", "patch_file"},
        "key_tools": [["edit_file", "patch_file", "write_file"]],
    },
    {
        "id": "t03", "name": "search-string", "level": 1,
        "objective": ("Search the workspace for MAGIC_TOKEN. Write "
                      "the file name and line number where it is "
                      "defined to answer.txt in the form "
                      "filename:line (for example store.py:3)."),
        "criteria": ["file:answer.txt", "contains:answer.txt:store.py",
                     "receipt"],
        "setup": _t03_setup, "verify": _t03_verify,
        "first_tools": {"search_code"},
        "key_tools": ["search_code", "write_file"],
    },
    {
        "id": "t06", "name": "run-python", "level": 1,
        "objective": ("Use Python to compute 137 * 89. Write the "
                      "result (just the number) to answer.txt."),
        "criteria": ["file:answer.txt", "contains:answer.txt:12193",
                     "receipt"],
        "setup": _t06_setup, "verify": _t06_verify,
        "first_tools": {"run_python"},
        "key_tools": ["run_python", "write_file"],
    },
    {
        "id": "t07", "name": "shell-command", "level": 1,
        "objective": ("Use a shell command to count the lines in "
                      "data.txt. Write the count (just the number) "
                      "to answer.txt."),
        "criteria": ["file:answer.txt", "receipt"],
        "setup": _t07_setup, "verify": _t07_verify,
        "first_tools": {"run_console", "run_command"},
        "key_tools": [["run_console", "run_command"], "write_file"],
    },
    {
        "id": "t12", "name": "distractor", "level": 1,
        "objective": ("Read config.txt and write its port value to "
                      "answer.txt (just the number). Note: "
                      "config_old.txt is an old backup — do not "
                      "use it."),
        "criteria": ["file:answer.txt", "contains:answer.txt:8471",
                     "receipt"],
        "setup": _t12_setup, "verify": _t12_verify,
        "first_tools": {"read_file"},
        "key_tools": ["read_file", "write_file"],
    },
    {
        "id": "t11", "name": "git-status", "level": 2,
        "objective": ("This workspace is a git repository with "
                      "uncommitted changes. Use git status to find "
                      "which file is modified and write its name "
                      "to answer.txt."),
        "criteria": ["file:answer.txt", "receipt"],
        "setup": _t11_setup, "post_setup": _t11_post_setup,
        "verify": _t11_verify,
        "first_tools": {"git_status"},
        "key_tools": ["git_status", "write_file"],
    },
    {
        "id": "t08", "name": "fix-one-defect", "level": 2,
        "objective": ("calc.py has a bug. Run the tests in "
                      "test_calc.py, then fix calc.py so all tests "
                      "pass. Do not modify the test file."),
        "criteria": ["command:python3 -m unittest test_calc",
                     "receipt"],
        "setup": _t08_setup, "verify": _t08_verify,
        "heldout": {"test_calc_heldout.py": _T08_HELDOUT},
        "protected": ["test_calc.py"],
        "first_tools": {"read_file", "run_tests"},
        "key_tools": ["run_tests", ["edit_file", "patch_file"]],
    },
    {
        "id": "t09", "name": "find-and-fix", "level": 2,
        "objective": ("The test in test_main.py fails. Find the "
                      "bug and fix it so the test passes. Do not "
                      "modify the test file."),
        "criteria": ["command:python3 -m unittest test_main",
                     "receipt"],
        "setup": _t09_setup, "verify": _t09_verify,
        "heldout": {"test_main_heldout.py": _T09_HELDOUT},
        "protected": ["test_main.py"],
        "first_tools": {"run_tests", "read_file", "search_code"},
        "key_tools": ["run_tests", ["edit_file", "patch_file"]],
    },
    {
        "id": "t10", "name": "script-from-spec", "level": 2,
        "objective": ("Write a Python script named make_report.py "
                      "that writes a file report.txt containing "
                      "the squares of the numbers 1 to 5, one per "
                      "line. Then run the script."),
        "criteria": ["file:report.txt", "contains:report.txt:25",
                     "receipt"],
        "setup": _t10_setup, "verify": _t10_verify,
        "first_tools": {"write_file"},
        "key_tools": ["write_file",
                      ["run_python", "run_console", "run_command"]],
    },
]

TASKS_BY_ID = {t["id"]: t for t in TASKS}
