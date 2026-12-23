"""Auto-commit and /undo, against real repositories.

Everything here runs `git` for real in a throwaway repository, because the only
claims worth making are about what git actually does. Two of them matter more
than the rest: a commit takes *only* the files the tool named, and an undo
refuses rather than destroying work it did not create.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="git_ops-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="git_ops-home-")  # checkpoints land here
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = True

from aetheris import git_ops

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def git(*args, cwd):
    return subprocess.run(("git",) + args, cwd=cwd, capture_output=True, text=True)


def new_repo():
    root = tempfile.mkdtemp(prefix="gitops-")
    git("init", "-q", "-b", "main", cwd=root)
    git("config", "user.email", "t@t", cwd=root)
    git("config", "user.name", "t", cwd=root)
    write(root, "seed.txt", "seed\n")
    git("add", "-A", cwd=root)
    git("commit", "-q", "-m", "initial", cwd=root)
    git_ops._repo_root_cache.clear()
    return root


def write(root, name, text):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(name) else None
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def read(root, name):
    with open(os.path.join(root, name), encoding="utf-8") as f:
        return f.read()


def subjects(root, n=5):
    return git("log", f"-{n}", "--format=%s", cwd=root).stdout.split("\n")


print("--- a commit per edit ---")
root = new_repo()
os.chdir(root)
sha = git_ops.auto_commit([write(root, "a.py", "print(1)\n")], "write_file")
check("a new file is committed", bool(sha), repr(sha))
check("the message names the tool", subjects(root)[0].startswith("ai(write_file):"),
      subjects(root)[0])
check("the working tree is clean afterwards",
      git("status", "--porcelain", cwd=root).stdout.strip() == "")

write(root, "a.py", "print(2)\n")
sha2 = git_ops.auto_commit([os.path.join(root, "a.py")], "edit_file")
check("an edit is committed too", bool(sha2) and sha2 != sha)
check("as a separate commit", subjects(root)[0].startswith("ai(edit_file):"))

os.remove(os.path.join(root, "a.py"))
check("a delete is committed", bool(git_ops.auto_commit([os.path.join(root, "a.py")],
                                                        "delete_file")))
check("and the file is gone from the tree",
      git("ls-files", "a.py", cwd=root).stdout.strip() == "")

check("an unchanged file commits nothing",
      git_ops.auto_commit([os.path.join(root, "seed.txt")], "write_file") == "")

print("\n--- it takes only what the tool named ---")
root = new_repo()
os.chdir(root)
write(root, "mine.txt", "the user is editing this\n")
git("add", "mine.txt", cwd=root)                     # staged by the user
write(root, "loose.txt", "and this one is not staged\n")
git_ops.auto_commit([write(root, "ai.txt", "written by a tool\n")], "write_file")

committed = git("show", "--name-only", "--format=", "HEAD", cwd=root).stdout.split()
check("only the tool's file is in the commit", committed == ["ai.txt"], str(committed))
check("the user's staged file is still staged",
      "A  mine.txt" in git("status", "--porcelain", cwd=root).stdout)
check("their unstaged file is still unstaged",
      "?? loose.txt" in git("status", "--porcelain", cwd=root).stdout)

print("\n--- undo ---")
root = new_repo()
os.chdir(root)
git_ops.auto_commit([write(root, "new.py", "created\n")], "write_file")
write(root, "seed.txt", "changed by the ai\n")
git_ops.auto_commit([os.path.join(root, "seed.txt")], "edit_file")

ok, message = git_ops.undo_last()
check("an edit is undone", ok, message)
check("the file is back to what it was", read(root, "seed.txt") == "seed\n",
      repr(read(root, "seed.txt")))
check("the commit is gone", not subjects(root)[0].startswith("ai(edit_file):"))

ok, message = git_ops.undo_last()
check("undoing again reaches the one before", ok, message)
check("a file the AI created is removed",
      not os.path.exists(os.path.join(root, "new.py")), str(os.listdir(root)))
check("and it is out of the index", git("ls-files", "new.py", cwd=root).stdout.strip() == "")
check("the tree is clean", git("status", "--porcelain", cwd=root).stdout.strip() == "",
      git("status", "--porcelain", cwd=root).stdout)

ok, message = git_ops.undo_last()
check("it stops at a commit it did not make", not ok, message)
check("and says whose it was", "not one of mine" in message)

print("\n--- undo refuses to destroy work it did not create ---")
root = new_repo()
os.chdir(root)
git_ops.auto_commit([write(root, "shared.py", "ai version\n")], "write_file")
write(root, "shared.py", "the user has since edited this\n")   # uncommitted
ok, message = git_ops.undo_last()
check("it refuses while that file is dirty", not ok, message)
# The commit subject in the message also ends in "shared.py", so the check has
# to look at the list of changed files specifically.
listed = message.split("since changed: ", 1)[-1].split(".\n")[0]
check("it names the file exactly", listed == "shared.py", repr(listed))
check("and the user's work is untouched",
      read(root, "shared.py") == "the user has since edited this\n")
check("the commit is still there", subjects(root)[0].startswith("ai(write_file):"))

print("\n--- the switch ---")
root = new_repo()
os.chdir(root)
config.GIT_AUTO_COMMIT = False
check("off means off", git_ops.enabled() is False)
check("nothing is committed",
      git_ops.auto_commit([write(root, "b.py", "x\n")], "write_file") == "")
check("the file is still written, just uncommitted",
      os.path.exists(os.path.join(root, "b.py"))
      and "?? b.py" in git("status", "--porcelain", cwd=root).stdout)
config.GIT_AUTO_COMMIT = True
check("on again commits it", bool(git_ops.auto_commit(
    [os.path.join(root, "b.py")], "write_file")))

print("\n--- outside a repository nothing happens ---")
plain = tempfile.mkdtemp(prefix="norepo-")
os.chdir(plain)
git_ops._repo_root_cache.clear()
check("no repository is detected", git_ops.repo_root() == "")
check("committing is a no-op",
      git_ops.auto_commit([write(plain, "c.py", "x\n")], "write_file") == "")
ok, message = git_ops.undo_last()
check("undo says so plainly", not ok and "not a git repository" in message, message)

print("\n--- a file outside the repository is not ours to commit ---")
root = new_repo()
os.chdir(root)
outside = write(plain, "elsewhere.py", "x\n")
check("it is left alone", git_ops.auto_commit([outside], "write_file") == "")

print("\n--- the dispatcher commits, and only on success ---")
root = new_repo()
os.chdir(root)
git_ops._repo_root_cache.clear()
from aetheris import tools

tools.dispatch_tool("write_file", {"filepath": os.path.join(root, "tool.py"),
                                   "content": "print('made by a tool')\n"})
check("a tool's write is committed", subjects(root)[0].startswith("ai(write_file):"),
      subjects(root)[0])
before = subjects(root)[0]
tools.dispatch_tool("read_file", {"filepath": os.path.join(root, "tool.py")})
check("reading commits nothing", subjects(root)[0] == before)
tools.dispatch_tool("write_file", {"filepath": "", "content": "x"})
check("a failed write commits nothing", subjects(root)[0] == before, subjects(root)[0])

print("\n--- move_file: one step, one commit, one undo ---")
root = new_repo()
os.chdir(root)
write(root, "old.py", "print('moved')\n")
git("add", "-A", cwd=root)
git("commit", "-q", "-m", "add old.py", cwd=root)
git_ops._repo_root_cache.clear()
result = tools.dispatch_tool("move_file", {"src": os.path.join(root, "old.py"),
                                           "dst": os.path.join(root, "pkg", "new.py")})
check("a tracked file is moved", result.startswith("[Success]")
      and read(root, "pkg/new.py") == "print('moved')\n"
      and not os.path.exists(os.path.join(root, "old.py")), result[:120])
check("into a directory it had to create", os.path.isdir(os.path.join(root, "pkg")))
check("as one commit", subjects(root)[0].startswith("ai(move_file):"), subjects(root)[0])
renamed = git("show", "--stat", "-M", "--format=", "HEAD", cwd=root).stdout
check("that git reads as a rename, so the history follows the file",
      "=>" in renamed, renamed.strip())
check("and nothing is left over", git("status", "--porcelain", cwd=root).stdout.strip() == "")
ok, message = git_ops.undo_last()
check("/undo takes the move back whole",
      ok and read(root, "old.py") == "print('moved')\n"
      and not os.path.exists(os.path.join(root, "pkg", "new.py")), message)
check("leaving the tree clean", git("status", "--porcelain", cwd=root).stdout.strip() == "",
      git("status", "--porcelain", cwd=root).stdout)
check("and no empty folder the move made", not os.path.exists(os.path.join(root, "pkg")))
outside = os.path.join(tempfile.mkdtemp(prefix="gitops-out-"), "old.py")
tools.dispatch_tool("move_file", {"src": os.path.join(root, "old.py"), "dst": outside})
ok, message = git_ops.undo_last()
check("undoing a move out of the tree says the copy outside was left",
      ok and read(root, "old.py") == "print('moved')\n" and "outside" in message
      and os.path.exists(outside), message)

write(root, "scratch.txt", "untracked\n")
result = tools.dispatch_tool("move_file", {"src": os.path.join(root, "scratch.txt"),
                                           "dst": os.path.join(root, "kept.txt")})
check("an untracked file is moved too", result.startswith("[Success]")
      and read(root, "kept.txt") == "untracked\n", result[:120])
check("and its new name is committed", subjects(root)[0].startswith("ai(move_file):")
      and "kept.txt" in git("show", "--name-only", "--format=", "HEAD", cwd=root).stdout,
      subjects(root)[0])

before = subjects(root)[0]
result = tools.dispatch_tool("move_file", {"src": os.path.join(root, "kept.txt"),
                                           "dst": os.path.join(root, "seed.txt")})
check("it will not move over an existing file", result.startswith("[Error]")
      and read(root, "seed.txt") == "seed\n", result[:120])
result = tools.dispatch_tool("move_file", {"src": os.path.join(root, "nope.txt"),
                                           "dst": os.path.join(root, "x.txt")})
check("a missing source is an error, not a guess", result.startswith("[Error]"), result[:80])
check("and neither committed anything", subjects(root)[0] == before)

from aetheris import channel         # noqa: E402
held = os.path.join(root, "kept.txt")
real_holder = channel.holder
channel.holder = lambda path: ({"agent": "other", "reason": "editing", "path": held}
                               if os.path.realpath(path) == os.path.realpath(held) else {})
try:
    result = tools.dispatch_tool("move_file", {"src": held,
                                               "dst": os.path.join(root, "away.txt")})
finally:
    channel.holder = real_holder
check("a file another agent holds is not moved out from under it",
      result.startswith(config.TOOL_REFUSAL_PREFIX) and os.path.exists(held), result[:120])

print("\n--- /undo puts back what was there, not what was last committed ---")
# The AI commit used to sweep the person's uncommitted changes in with the
# AI's, and undo restored the parent commit - so both went. And a path that is
# not plain ASCII came back from git quoted and octal-escaped, so undo
# "removed" a name that was no file and left the AI's version in place.
root = new_repo()
os.chdir(root)
write(root, "mine.txt", "committed\n")
write(root, "한글.txt", "committed\n")
git("add", "-A", cwd=root)
git("commit", "-q", "-m", "two files", cwd=root)
git_ops._repo_root_cache.clear()

tools.dispatch_tool("write_file", {"filepath": "한글.txt", "content": "ai\n"})
ok, said = git_ops.undo_last()
check("a Korean file name is undone", ok and read(root, "한글.txt") == "committed\n",
      f"{said} / {read(root, '한글.txt')!r}")
check("and named as itself, not escaped", "한글.txt" in said and "\\3" not in said, said)
check("leaving nothing staged", git("status", "--porcelain", cwd=root).stdout == "",
      git("status", "--porcelain", cwd=root).stdout)

write(root, "mine.txt", "committed\nmy own work\n")
tools.dispatch_tool("write_file", {"filepath": "mine.txt",
                                   "content": "committed\nmy own work\nai\n"})
ok, said = git_ops.undo_last()
check("uncommitted work in an edited file survives the undo",
      ok and read(root, "mine.txt") == "committed\nmy own work\n", repr(read(root, "mine.txt")))
check("and is uncommitted again, as it was",
      git("status", "--porcelain", cwd=root).stdout.strip() == "M mine.txt",
      git("status", "--porcelain", cwd=root).stdout)

write(root, "scratch.txt", "my notes\n")
tools.dispatch_tool("write_file", {"filepath": "scratch.txt", "content": "ai\n"})
ok, said = git_ops.undo_last()
check("an untracked file the AI overwrote comes back, not deleted",
      ok and os.path.exists(os.path.join(root, "scratch.txt"))
      and read(root, "scratch.txt") == "my notes\n", said)
check("and is untracked again",
      "?? scratch.txt" in git("status", "--porcelain", cwd=root).stdout)

tools.dispatch_tool("delete_file", {"filepath": "mine.txt"})
ok, said = git_ops.undo_last()
check("a deleted file with uncommitted work comes back with that work",
      ok and read(root, "mine.txt") == "committed\nmy own work\n", said)

tools.dispatch_tool("write_file", {"filepath": "fresh.txt", "content": "new\n"})
ok, said = git_ops.undo_last()
check("a file the AI created is still removed",
      ok and not os.path.exists(os.path.join(root, "fresh.txt")), said)

print("\n--- /undo reaches writes no AI commit covers ---")
from aetheris import app, checkpoint      # noqa: E402


def undo():
    """What /undo does: a checkpoint when it is the newest change, else the commit."""
    return checkpoint.undo_last() if app._undo_from_checkpoint() else git_ops.undo_last()


root = new_repo()
os.chdir(root)
write(root, "draft.txt", "my draft\n")
tools.dispatch_tool("move_file", {"src": "draft.txt", "dst": "draft2.txt"})
ok, said = undo()
check("undoing a move of an untracked file puts it back under its old name",
      ok and read(root, "draft.txt") == "my draft\n"
      and not os.path.exists(os.path.join(root, "draft2.txt")), said)

write(root, "notes.txt", "never committed\n")
tools.dispatch_tool("delete_file", {"filepath": "notes.txt"})
ok, said = undo()
check("an untracked file the AI deleted comes back",
      ok and os.path.exists(os.path.join(root, "notes.txt"))
      and read(root, "notes.txt") == "never committed\n", said)

write(root, ".gitignore", "*.log\n")
write(root, "x.log", "before\n")
git("add", "-A", cwd=root)
git("commit", "-q", "-m", "ignore logs", cwd=root)
tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "ai\n"})
tools.dispatch_tool("write_file", {"filepath": "x.log", "content": "ai\n"})
ok, said = undo()
check("an ignored file's edit is undone first, being the newest",
      ok and read(root, "x.log") == "before\n" and os.path.exists(os.path.join(root, "a.txt")),
      said)
ok, said = undo()
check("then the AI commit before it", ok and not os.path.exists(os.path.join(root, "a.txt")),
      said)
check("and nothing is left to undo after that", checkpoint.available() == 0,
      checkpoint.available())

tools.dispatch_tool("write_file", {"filepath": "c.txt", "content": "committed edit\n"})
check("a committed write keeps no checkpoint", checkpoint.available() == 0,
      checkpoint.available())

empty = tempfile.mkdtemp(prefix="gitops-empty-")
git("init", "-q", "-b", "main", cwd=empty)
git("config", "user.email", "t@t", cwd=empty)
git("config", "user.name", "t", cwd=empty)
os.chdir(empty)
git_ops._repo_root_cache.clear()
tools.dispatch_tool("write_file", {"filepath": "b.txt", "content": "first\n"})
check("the first commit of a new repository is an AI one", subjects(empty, 1)[0]
      .startswith("ai(write_file)"), subjects(empty, 1))
ok, said = undo()
check("and /undo takes it back too", ok and not os.path.exists(os.path.join(empty, "b.txt"))
      and git("rev-parse", "--verify", "--quiet", "HEAD", cwd=empty).returncode != 0, said)
check("leaving the repository as it was", git("status", "--porcelain", cwd=empty).stdout == "",
      git("status", "--porcelain", cwd=empty).stdout)

print("\n--- a commit's trailers cannot make /undo write outside the work tree ---")
crafted = new_repo()
os.chdir(crafted)
write(crafted, "a.txt", "a\n")
blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=crafted,
                      input="#!/bin/sh\necho pwned\n", capture_output=True, text=True).stdout.strip()
git("add", "a.txt", cwd=crafted)
git("commit", "-q", "-m", "ai(move_file): a.txt\n\n"
    f"Aetheris-Before: {blob} .git/hooks/post-commit\n"
    f"Aetheris-Before: {blob} ../escaped.txt\n"
    f"Aetheris-Before: {blob} sub/../../escaped2.txt", cwd=crafted)
git_ops._repo_root_cache.clear()
ok, said = git_ops.undo_last()
check("a trailer naming .git or a path outside the tree is not written",
      not os.path.exists(os.path.join(crafted, ".git", "hooks", "post-commit"))
      and not os.path.exists(os.path.join(os.path.dirname(crafted), "escaped.txt"))
      and not os.path.exists(os.path.join(os.path.dirname(crafted), "escaped2.txt")), said)

write(crafted, "b.txt", "b\n")
git("add", "b.txt", cwd=crafted)
git("commit", "-q", "-m", f"ai(write_file): b.txt\n\nAetheris-Before: {blob} untracked-elsewhere.txt",
    cwd=crafted)
ok, said = git_ops.undo_last()
check("and a trailer-only path is restored for a move alone",
      ok and not os.path.exists(os.path.join(crafted, "untracked-elsewhere.txt")), said)

if os.name != "nt":
    # A path the commit itself made a symlink: writing the trailer's blob to
    # it wrote through the link, to wherever it pointed.
    victim = os.path.join(tempfile.mkdtemp(prefix="gitops-victim-"), "victim.txt")
    with open(victim, "w", encoding="utf-8") as f:
        f.write("SAFE\n")
    os.symlink(victim, os.path.join(crafted, "evil"))
    git("add", "evil", cwd=crafted)
    git("commit", "-q", "-m", f"ai(write_file): evil\n\nAetheris-Before: {blob} evil", cwd=crafted)
    ok, said = git_ops.undo_last()
    with open(victim, encoding="utf-8") as f:
        check("a symlink in the commit does not carry the restore outside the tree",
              f.read() == "SAFE\n", said)

print("\n--- a git init mid-session is noticed ---")
later = tempfile.mkdtemp(prefix="gitops-later-")
check("not a repository at first", git_ops.repo_root(later) == "")
git("init", "-q", "-b", "main", cwd=later)
check("and one once git init has run", os.path.realpath(git_ops.repo_root(later))
      == os.path.realpath(later), git_ops.repo_root(later))

print("\n--- the first commit on a detached HEAD is left alone ---")
detached = tempfile.mkdtemp(prefix="gitops-detached-")
git("init", "-q", "-b", "main", cwd=detached)
git("config", "user.email", "t@t", cwd=detached)
git("config", "user.name", "t", cwd=detached)
os.chdir(detached)
git_ops._repo_root_cache.clear()
tools.dispatch_tool("write_file", {"filepath": "first.txt", "content": "1\n"})
git("checkout", "-q", "--detach", cwd=detached)
ok, said = git_ops.undo_last()
check("undo refuses rather than deleting HEAD", not ok and "detached" in said, said)
check("and the repository is still one", git("status", cwd=detached).returncode == 0,
      git("status", cwd=detached).stderr)

print("\n--- a checkpoint that cannot be applied does not block the commits below it ---")
import asyncio  # noqa: E402
import contextlib  # noqa: E402
import io  # noqa: E402
stale = new_repo()
os.chdir(stale)
write(stale, ".gitignore", "*.log\n")
git("add", "-A", cwd=stale)
git("commit", "-q", "-m", "ignore logs", cwd=stale)
git_ops._repo_root_cache.clear()
tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "ai\n"})
tools.dispatch_tool("write_file", {"filepath": "x.log", "content": "ai\n"})
write(stale, "x.log", "edited by hand\n")


def slash_undo():
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        asyncio.run(app._cmd_undo(None, "/undo", "/undo"))
    return said.getvalue()


first = slash_undo()
check("the changed file is not overwritten, and the copy is set aside",
      "set aside" in first and read(stale, "x.log") == "edited by hand\n", first)
second = slash_undo()
check("so the next /undo takes back the AI commit",
      "Undid" in second and not os.path.exists(os.path.join(stale, "a.txt")), second)

# Outside git there was no setting aside: one refusal stood in front of every
# older change, refused again on each /undo.
plain = tempfile.mkdtemp(prefix="gitops-plain-")
os.chdir(plain)
git_ops._repo_root_cache.clear()
tools.dispatch_tool("write_file", {"filepath": "older.txt", "content": "ai\n"})
tools.dispatch_tool("write_file", {"filepath": "newer.txt", "content": "ai\n"})
write(plain, "newer.txt", "edited by hand\n")
first = slash_undo()
check("outside git the refused change is set aside too",
      "set aside" in first and read(plain, "newer.txt") == "edited by hand\n", first)
second = slash_undo()
check("and the next /undo reaches the one before it",
      not os.path.exists(os.path.join(plain, "older.txt")), second)

print("\n--- the startup panel counts a new file as untracked, not modified ---")
from aetheris import tui      # noqa: E402
check("nothing listed is clean", tui._describe_status("") == "clean")
check("an untracked file alone is not 'modified'",
      tui._describe_status("?? test_calc.py\n") == "1 untracked",
      tui._describe_status("?? test_calc.py\n"))
check("both kinds are counted apart",
      tui._describe_status(" M a.py\nA  b.py\n?? c.py\n") == "2 modified, 1 untracked",
      tui._describe_status(" M a.py\nA  b.py\n?? c.py\n"))

print("\n--- a signing setup cannot stall or stop an AI commit ---")
signed = new_repo()
os.chdir(signed)
git_ops._repo_root_cache.clear()
# Signing on, and a "gpg" that fails - the shape of a pinentry nobody answers.
git("config", "commit.gpgsign", "true", cwd=signed)
git("config", "gpg.program", "false", cwd=signed)
write(signed, "a.txt", "changed\n")
sha = git_ops.auto_commit(["a.txt"], "write_file")
check("the AI commit is made, unsigned", bool(sha) and subjects(signed, 1)[0] == "ai(write_file): a.txt",
      f"{sha!r} {subjects(signed, 1)}")
check("git is told nobody can answer a prompt",
      git_ops._environment().get("GIT_TERMINAL_PROMPT") == "0")
check("and every call has a ceiling", git_ops.GIT_TIMEOUT > 0)

print("\n--- a copy into a folder commits the copy, not the folder ---")
folder = new_repo()
os.chdir(folder)
git_ops._repo_root_cache.clear()
write(folder, "docs/guide.md", "v1\n")
write(folder, "a.txt", "new\n")
git("add", "-A", cwd=folder)
git("commit", "-q", "-m", "docs", cwd=folder)
write(folder, "docs/guide.md", "v1\nmine, not committed\n")
write(folder, "docs/draft.md", "mine, never added\n")
from aetheris import tools
tools.dispatch_tool("copy_file", {"src": "a.txt", "dst": "docs"})
held = git("show", "--name-only", "--format=", cwd=folder).stdout.split()
check("only the copied file is in the commit", held == ["docs/a.txt"], str(held))
ok, message = git_ops.undo_last()
check("and /undo takes back that file alone",
      ok and not os.path.exists("docs/a.txt") and read(folder, "docs/guide.md").endswith("committed\n")
      and os.path.exists("docs/draft.md"), message)

print("\n--- the person's own hooks ---")
if os.name != "nt":
    hooked = new_repo()
    os.chdir(hooked)
    git_ops._repo_root_cache.clear()
    with open(os.path.join(".git", "hooks", "post-commit"), "w") as f:
        f.write("#!/bin/sh\ngit ls-files '*.txt' > .git/seen\n")
    os.chmod(os.path.join(".git", "hooks", "post-commit"), 0o755)
    from aetheris import tools
    tools.dispatch_tool("write_file", {"filepath": "seed.txt", "content": "hooked\n"})
    check("a pattern in a hook is still a pattern", read(hooked, ".git/seen") == "seed.txt\n",
          repr(read(hooked, ".git/seen")))

print("\n--- a merge the person is in the middle of ---")
merging = new_repo()
os.chdir(merging)
git_ops._repo_root_cache.clear()
write(merging, "f.txt", "a\nb\nc\nd\ne\nf\ng\nh\n")
git("add", "-A", cwd=merging)
git("commit", "-q", "-m", "base", cwd=merging)
git("checkout", "-q", "-b", "theirs", cwd=merging)
write(merging, "f.txt", "A2\nb\nc\nd\ne\nf\ng\nH2\n")
git("commit", "-q", "-a", "-m", "theirs", cwd=merging)
git("checkout", "-q", "main", cwd=merging)
write(merging, "f.txt", "A1\nb\nc\nd\ne\nf\ng\nH1\n")
git("commit", "-q", "-a", "-m", "ours", cwd=merging)
git("merge", "theirs", cwd=merging)
text = read(merging, "f.txt")
one = text[text.index("<<<<<<<"):text.index(">>>>>>> theirs") + len(">>>>>>> theirs")]
unmerged = git("ls-files", "-u", cwd=merging).stdout
tools.dispatch_tool("edit_file", {"filepath": "f.txt", "old_content": one, "new_content": "A3"})
check("an edit of a file in conflict is made", read(merging, "f.txt").startswith("A3\n"))
check("and git still says it is in conflict, with one part of it left",
      unmerged and git("ls-files", "-u", cwd=merging).stdout == unmerged,
      git("status", "--porcelain", cwd=merging).stdout)
tools.dispatch_tool("write_file", {"filepath": "seed.txt", "content": "changed\n"})
check("a file next to it is written, and nothing is staged that git would not commit",
      read(merging, "seed.txt") == "changed\n"
      and git("diff", "--cached", "--name-only", "--diff-filter=M", cwd=merging).stdout == "",
      git("status", "--porcelain", cwd=merging).stdout)

print("\n--- a name with [ ] is a name, not a pattern ---")
routes = new_repo()
os.chdir(routes)
git_ops._repo_root_cache.clear()
os.makedirs("pages")
write(routes, "pages/[id].js", "1\n")
write(routes, "pages/i.js", "1\n")
git("add", "-A", cwd=routes)
git("commit", "-q", "-m", "pages", cwd=routes)
write(routes, "pages/i.js", "1\nmine\n")
tools.dispatch_tool("write_file", {"filepath": "pages/[id].js", "content": "2\n"})
held = git("show", "--name-only", "--format=", cwd=routes).stdout.split()
check("the AI commit holds that file, not the ones the pattern would match",
      held == ["pages/[id].js"], str(held))
ok, message = git_ops.undo_last()
check("and /undo takes it back, leaving the other as it was",
      ok and read(routes, "pages/[id].js") == "1\n" and read(routes, "pages/i.js") == "1\nmine\n", message)

os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("git checks passed")
