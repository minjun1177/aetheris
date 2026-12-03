"""Lint-on-edit: a broken file written through dispatch comes back with the
linter's complaint attached; a clean one comes back as it was.

The linter table is pinned to the syntax check, which every machine has, so
the result does not depend on whether ruff or pyright happen to be installed.
"""
import os
import sys
import tempfile

os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="diag-home-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = False

from aetheris import diagnostics, tools

diagnostics.LINTERS = {".py": ((sys.executable, "-c", diagnostics._SYNTAX, "{path}"),)}

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


here = os.getcwd()
os.chdir(tempfile.mkdtemp(prefix="diag-work-"))

result = tools.dispatch_tool("write_file", {"filepath": "bad.py", "content": "def f(:\n    pass\n"})
check("a syntax error comes back with the result", "[Diagnostics]" in result and "bad.py" in result, result[-300:])
check("and the write itself still happened", os.path.isfile("bad.py"))

result = tools.dispatch_tool("write_file", {"filepath": "good.py", "content": "x = 1\n"})
check("a clean file gets no diagnostics", "[Diagnostics]" not in result, result[-200:])

result = tools.dispatch_tool("write_file", {"filepath": "notes.txt", "content": "def f(:\n"})
check("a file with no linter is left alone", "[Diagnostics]" not in result)

config.LINT_ON_EDIT = False
result = tools.dispatch_tool("write_file", {"filepath": "bad2.py", "content": "def f(:\n"})
check("LINT_ON_EDIT off turns it off", "[Diagnostics]" not in result)
config.LINT_ON_EDIT = True

config.LINT_OUTPUT_CHARS = 200
long = diagnostics.check(["bad.py"] * 20)
check("the output is capped", len(long) < 600 and "cut" in long, len(long))

diagnostics.LINTERS = {".py": (("no-such-linter-xyz", "{path}"),)}
check("a linter that is not installed is skipped", diagnostics.check(["bad.py"]) == "")

os.chdir(here)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("diagnostics checks passed")
