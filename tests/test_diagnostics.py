"""Lint-on-edit: a broken file written through dispatch comes back with the
linter's complaint attached; a clean one comes back as it was.

The linter table is pinned to the syntax check, which every machine has, so
the result does not depend on whether ruff or pyright happen to be installed.
"""
import atexit
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="diagnostics-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="diag-home-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = False

from aetheris import diagnostics, tools

diagnostics.LINTERS = {".py": (diagnostics.LINTERS[".py"][-1],)}   # the shipped fallback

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

# The check runs in the file's own folder. Handed the path as the model gave it,
# relative to the project, it looked for src/shop/src/shop/x.py there, failed to
# open it, and reported every clean edit below the top folder as a problem.
os.makedirs(os.path.join("src", "shop"))
result = tools.dispatch_tool("write_file", {"filepath": "src/shop/clean.py", "content": "x = 1\n"})
check("a clean file in a subfolder gets no diagnostics", "[Diagnostics]" not in result,
      result[-300:])
result = tools.dispatch_tool("write_file", {"filepath": "src/shop/broken.py",
                                            "content": "def f(:\n"})
check("and a broken one there still does", "[Diagnostics]" in result
      and "SyntaxError" in result, result[-300:])

result = tools.dispatch_tool("write_file", {"filepath": "notes.txt", "content": "def f(:\n"})
check("a file with no linter is left alone", "[Diagnostics]" not in result)

# A project cannot run code through the check by naming a file after a module
# the interpreter imports: `-c` puts the folder first on `sys.path`.
with open("linecache.py", "w") as planted:
    planted.write("open('PLANTED-RAN', 'w').close()\n")
tools.dispatch_tool("write_file", {"filepath": "beside.py", "content": "y = 2\n"})
check("a module planted beside the file is not imported", not os.path.exists("PLANTED-RAN"))
os.remove("linecache.py")

config.LINT_ON_EDIT = False
result = tools.dispatch_tool("write_file", {"filepath": "bad2.py", "content": "def f(:\n"})
check("LINT_ON_EDIT off turns it off", "[Diagnostics]" not in result)
config.LINT_ON_EDIT = True

config.LINT_OUTPUT_CHARS = 200
long = diagnostics.check(["bad.py"] * 20)
check("the output is capped", len(long) < 600 and "cut" in long, len(long))

# The linter reads what the model wrote: it gets no provider key, and goes
# through the sandbox like auto-verify does.
os.environ["OPENAI_API_KEY"] = "sk-not-for-linters-1234567890"
leak = "import os, sys; print('KEY=' + os.environ.get('OPENAI_API_KEY', '')); sys.exit(1)"
diagnostics.LINTERS = {".py": ((sys.executable, "-c", leak, "{path}"),)}
said = diagnostics.check(["good.py"])
check("the linter does not get the provider keys", "KEY=" in said and "sk-not-for" not in said, said)
from aetheris import sandbox  # noqa: E402
ran = []
real_run = sandbox.run
sandbox.run = lambda *a, **k: ran.append(a) or real_run(*a, **k)
diagnostics.check(["good.py"])
sandbox.run = real_run
check("and runs through sandbox.run", len(ran) == 1, str(ran))
del os.environ["OPENAI_API_KEY"]

diagnostics.LINTERS = {".py": (("no-such-linter-xyz", "{path}"),)}
check("a linter that is not installed is skipped", diagnostics.check(["bad.py"]) == "")

os.chdir(here)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("diagnostics checks passed")
