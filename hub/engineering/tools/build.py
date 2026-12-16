"""Build/test discovery helpers (deterministic, model-free)."""
import os
import re

from .shell import run_build, run_tests  # noqa: F401  (re-exported)

BUILD_FILES = ("Makefile", "CMakeLists.txt", "Cargo.toml", "go.mod",
               "package.json", "pyproject.toml", "setup.py",
               "build.gradle", "pom.xml", "meson.build", "SConstruct")


def discover_build(ctx, args=None):
    found = []
    for name in BUILD_FILES:
        if os.path.isfile(os.path.join(ctx.workspace, name)):
            found.append(name)
    tests = []
    for base, dirs, files in os.walk(ctx.workspace):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in sorted(files):
            if re.match(r"test_.+\.py$|.+_test\.py$", name):
                tests.append(os.path.relpath(
                    os.path.join(base, name), ctx.workspace).replace(os.sep, "/"))
    return {"ok": True, "build_files": found, "test_files": tests[:200]}
