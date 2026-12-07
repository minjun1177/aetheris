"""read_notebook and edit_notebook, through dispatch, on a real .ipynb file."""
import atexit
import json
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="notebook-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="nb-home-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = False
config.LINT_ON_EDIT = False

from aetheris import checkpoint, tools

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def load():
    with open("nb.ipynb", encoding="utf-8") as f:
        return json.load(f)


os.chdir(tempfile.mkdtemp(prefix="nb-work-"))
with open("nb.ipynb", "w", encoding="utf-8") as f:
    json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "markdown", "metadata": {}, "source": ["# Title\n", "intro"]},
        {"cell_type": "code", "metadata": {}, "execution_count": 3,
         "source": ["x = 1\n", "print(x)"],
         "outputs": [{"output_type": "stream", "name": "stdout", "text": ["1\n"]}]},
    ]}, f)

shown = tools.dispatch_tool("read_notebook", {"filepath": "nb.ipynb"})
check("cells are numbered with their type", "cell 0 (markdown)" in shown and "cell 1 (code)" in shown, shown)
check("source is shown as code, not JSON", "x = 1\nprint(x)" in shown)
check("and outputs as text", "output of cell 1" in shown and "\n1" in shown)

result = tools.dispatch_tool("edit_notebook", {"filepath": "nb.ipynb", "cell": 1,
                                               "content": "x = 2\nprint(x * 2)"})
nb = load()
check("replace writes the new source", result.startswith("[Success]")
      and "".join(nb["cells"][1]["source"]) == "x = 2\nprint(x * 2)", result)
check("as nbformat lines", nb["cells"][1]["source"] == ["x = 2\n", "print(x * 2)"])
check("and clears the stale outputs", nb["cells"][1]["outputs"] == []
      and nb["cells"][1]["execution_count"] is None)
check("the rest of the notebook is kept", nb["nbformat"] == 4 and nb["cells"][0]["source"] == ["# Title\n", "intro"])

tools.dispatch_tool("edit_notebook", {"filepath": "nb.ipynb", "cell": 1, "mode": "insert",
                                      "cell_type": "markdown", "content": "## Step"})
nb = load()
check("insert puts a new cell at that number",
      len(nb["cells"]) == 3 and nb["cells"][1]["cell_type"] == "markdown"
      and "outputs" not in nb["cells"][1])
check("a 4.5 notebook's new cell has an id of its own, as nbformat requires",
      isinstance(nb["cells"][1].get("id"), str) and 1 <= len(nb["cells"][1]["id"]) <= 64
      and nb["cells"][1]["id"] not in [c.get("id") for i, c in enumerate(nb["cells"]) if i != 1],
      str(nb["cells"][1]))

empty = tools.dispatch_tool("edit_notebook", {"filepath": "nb.ipynb", "cell": 2})
check("a replace that carried no content leaves the cell alone",
      "no content" in empty and load()["cells"][2]["source"] == ["x = 2\n", "print(x * 2)"], empty)

tools.dispatch_tool("edit_notebook", {"filepath": "nb.ipynb", "cell": 0, "mode": "delete"})
check("delete takes it out", len(load()["cells"]) == 2)

bad = tools.dispatch_tool("edit_notebook", {"filepath": "nb.ipynb", "cell": 9, "content": "x"})
check("a cell that is not there is refused", "no cell 9" in bad, bad)

ok, message = checkpoint.undo_last()
check("an edit can be undone like any other", ok and len(load()["cells"]) == 3, message)

with open("plain.ipynb", "w", encoding="utf-8") as f:
    f.write("not json")
bad = tools.dispatch_tool("read_notebook", {"filepath": "plain.ipynb"})
check("a file that is not a notebook says so", bad.startswith("[Error]"), bad)

config.AUTO_ALLOW = False
asked = []
real_prompt = tools._approval_prompt
tools._approval_prompt = lambda label, details, rule="", **k: asked.append(label) or False
try:
    outside = tempfile.mkdtemp(prefix="nb-outside-")
    refused = tools.dispatch_tool("read_notebook", {"filepath": os.path.join(outside, "x.ipynb")})
finally:
    tools._approval_prompt = real_prompt
check("reading outside the project is asked about", asked == ["Read Outside The Project"]
      and refused.startswith("[System]"), f"{asked} {refused}")

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("notebook checks passed")
