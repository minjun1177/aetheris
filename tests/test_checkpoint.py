"""Checkpoints: /undo outside git, through the real dispatch path.

Runs in a directory that is not a repository, with its own AETHERIS_HOME, and
writes through `tools.dispatch_tool` so the snapshot is taken where it is in
real use. The claim that matters most: undo refuses a file changed since.
"""
import atexit
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="checkpoint-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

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

print("\n--- another session's edit is not this one's to undo ---")
import json  # noqa: E402
tools.dispatch_tool("write_file", {"filepath": "theirs.txt", "content": "from the other one\n"})
mine = checkpoint._entries(mine=True)[-1]
os.rename(mine, mine.rsplit("-", 1)[0] + "-999999999")     # as if another process wrote it
check("it is not counted", checkpoint.available() == 0, checkpoint.available())
ok, message = checkpoint.undo_last()
check("and /undo leaves it", not ok and os.path.exists("theirs.txt"), message)

import importlib  # noqa: E402
tools.dispatch_tool("write_file", {"filepath": "earlier.txt", "content": "from an earlier run\n"})
importlib.reload(checkpoint)            # a new process that was given the same process id
ok, message = checkpoint.undo_last()
check("nor is one of an earlier process that had this one's id",
      not ok and os.path.exists("earlier.txt"), message)

print("\n--- what undo will not overwrite ---")
tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "edited\n"})
entry = checkpoint._entries(mine=True)[-1]
manifest = json.load(open(os.path.join(entry, "manifest.json")))
for record in manifest["files"]:
    record.pop("after", None)
json.dump(manifest, open(os.path.join(entry, "manifest.json"), "w"))
ok, message = checkpoint.undo_last()
check("a checkpoint that was never sealed is refused, not applied blind",
      not ok and read("a.txt") == "edited\n", message)
shutil.rmtree(entry)

if os.name != "nt":
    with open("real.txt", "w", encoding="utf-8") as f:
        f.write("real before\n")
    os.symlink("real.txt", "link.txt")
    tools.dispatch_tool("write_file", {"filepath": "link.txt", "content": "through the link\n"})
    ok, message = checkpoint.undo_last()
    check("undo through a symlink puts the real file back and keeps the link",
          ok and os.path.islink("link.txt") and read("real.txt") == "real before\n", message)

if os.name != "nt" and os.geteuid() != 0:
    print("\n--- a restore that fails halfway says which files went back ---")
    for name in ("one", "two"):
        os.makedirs(name, exist_ok=True)
        with open(os.path.join(name, "f.txt"), "w", encoding="utf-8") as f:
            f.write(f"{name} before\n")
    entry = checkpoint.save(["one/f.txt", "two/f.txt"], "write_both")
    for name in ("one", "two"):
        with open(os.path.join(name, "f.txt"), "w", encoding="utf-8") as f:
            f.write(f"{name} after\n")
    checkpoint.seal(entry)
    import asyncio
    import contextlib
    import io
    from aetheris import app

    def slash_undo():
        # The command itself, which sets a refused checkpoint aside.
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            asyncio.run(app._cmd_undo(None, "/undo", "/undo"))
        return shown.getvalue()

    os.chmod("two", 0o500)          # the second file's folder can no longer be written
    try:
        said, raised = slash_undo(), ""
    except OSError as e:
        said, raised = "", repr(e)
    finally:
        os.chmod("two", 0o700)
    check("it does not raise", not raised, raised)
    check("it is not a success, and names what went back and what did not",
          "Could not finish" in said and "one" in said and "two" in said, said)
    check("and the rest is not set aside", "set aside" not in said, said)
    check("it says the next /undo finishes the rest", "/undo again" in said, said)
    said = slash_undo()
    check("once the folder can be written again, /undo finishes the rest",
          read("two/f.txt") == "two before\n" and read("one/f.txt") == "one before\n", said)

    print("\n--- ...and when even what is left cannot be noted, it is set aside ---")
    for name in ("three", "four"):
        os.makedirs(name, exist_ok=True)
        with open(os.path.join(name, "f.txt"), "w", encoding="utf-8") as f:
            f.write(f"{name} before\n")
    entry = checkpoint.save(["three/f.txt", "four/f.txt"], "write_both")
    for name in ("three", "four"):
        with open(os.path.join(name, "f.txt"), "w", encoding="utf-8") as f:
            f.write(f"{name} after\n")
    checkpoint.seal(entry)
    from aetheris import atomic

    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")

    write_json = atomic.write_json
    atomic.write_json = full_disk
    os.chmod("four", 0o500)
    try:
        said = slash_undo()
    finally:
        os.chmod("four", 0o700)
        atomic.write_json = write_json
    check("it does not promise a retry", "/undo again to finish" not in said, said)
    check("it says the checkpoint is set aside", "set aside" in said, said)
    check("the checkpoint is gone, the file it reached back, the other not",
          entry not in checkpoint._entries(mine=True)
          and read("three/f.txt") == "three before\n" and read("four/f.txt") == "four after\n",
          said)

print("\n--- a copy into a folder that replaces a file there ---")
from aetheris import tools
place = tempfile.mkdtemp(prefix="into-folder-")
os.chdir(place)
os.makedirs("docs")
for name, text in (("a.txt", "new\n"), ("docs/a.txt", "precious\n")):
    with open(name, "w", encoding="utf-8") as handle:
        handle.write(text)
tools.dispatch_tool("copy_file", {"src": "a.txt", "dst": "docs"})
check("the copy happened", read("docs/a.txt") == "new\n")
ok, said = checkpoint.undo_last()
check("and /undo puts the replaced file back", ok and read("docs/a.txt") == "precious\n", said)

os.chdir(here)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("checkpoint checks passed")
