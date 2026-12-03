"""Checkpoints: /undo outside git, through the real dispatch path.

Runs in a directory that is not a repository, with its own AETHERIS_HOME, and
writes through `tools.dispatch_tool` so the snapshot is taken where it is in
real use. The claim that matters most: undo refuses a file changed since.
"""
import os
import sys
import tempfile

HOME = tempfile.mkdtemp(prefix="ckpt-home-")
os.environ["AETHERIS_HOME"] = HOME
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = True

from aetheris import checkpoint, tools

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


here = os.getcwd()
work = tempfile.mkdtemp(prefix="ckpt-work-")
os.chdir(work)
with open("a.txt", "w", encoding="utf-8") as f:
    f.write("original\n")

tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "changed\n"})
check("the write went through", read("a.txt") == "changed\n", repr(read("a.txt")))
check("one checkpoint taken", checkpoint.available() == 1, checkpoint.available())
check("it lives under AETHERIS_HOME", checkpoint._root().startswith(HOME))

ok, message = checkpoint.undo_last()
check("undo puts the original back", ok and read("a.txt") == "original\n", message)
check("and uses the checkpoint up", checkpoint.available() == 0)

tools.dispatch_tool("write_file", {"filepath": "new.txt", "content": "x\n"})
ok, message = checkpoint.undo_last()
check("undo of a created file removes it", ok and not os.path.exists("new.txt"), message)

tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "ai\n"})
with open("a.txt", "w", encoding="utf-8") as f:
    f.write("person\n")
ok, message = checkpoint.undo_last()
check("undo refuses a file changed since", not ok and read("a.txt") == "person\n", message)
checkpoint._entries() and __import__("shutil").rmtree(checkpoint._entries()[-1])

tools.dispatch_tool("edit_file", {"filepath": "missing.txt", "old": "x", "new": "y"})
check("a failed edit leaves no checkpoint", checkpoint.available() == 0, checkpoint.available())

ok, message = checkpoint.undo_last()
check("nothing to undo says so", not ok and "no checkpoints" in message, message)

os.chdir(here)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("checkpoint checks passed")
