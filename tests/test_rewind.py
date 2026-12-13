"""`/rewind`: the conversation as it was before the last prompt, and that prompt back.

A bad turn costs the turns after it: a small model writes its next answer on
top of the failed calls and the abandoned plan. What is checked: the history
goes back to exactly what it was - channel notes kept, compaction undone - the
prompt returns to the box, the checklist goes back with it, the files do not
and the commits they are in are named, and a different conversation never
inherits the points of the last one.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="rewind-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="rewind-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.SAVE_CHAT_HISTORY = False

import inspect                                              # noqa: E402
from aetheris import app, git_ops, providers, rewind, todos  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def say(role, text):
    return {"role": role, "content": text}


print("--- the points ---")
rewind.forget()
messages = [say("system", "s")]
rewind.mark(messages, "first")
messages += [say("user", "first"), say("assistant", "one")]
config.TODOS[:] = todos.parse("[ ] a")
rewind.mark(messages, "second")
messages += [say("user", "second"), say("assistant", "<tool_call>x</tool_call>"),
             say("user", "[tool result]"), say("assistant", "two")]
config.TODOS[:] = todos.parse("[x] a\n[ ] b")
holder = messages
check("one point per prompt", rewind.available() == 2)

taken = rewind.rewind(messages, 1)
check("the history is what it was before the prompt",
      messages == [say("system", "s"), say("user", "first"), say("assistant", "one")],
      str(messages))
check("changed in place, so everything holding the list sees it", holder is messages)
check("the prompt comes back", taken["prompt"] == "second")
check("the checklist goes back too", [i["text"] for i in config.TODOS] == ["a"]
      and not config.TODOS[0]["done"], str(config.TODOS))
check("and that point is used up", rewind.available() == 1)
check("more than there are is refused, and nothing changes",
      rewind.rewind(messages, 2) is None and len(messages) == 3)
check("so is none", rewind.rewind(messages, 0) is None)

print("\n--- what the history looked like is kept, not where it was cut ---")
rewind.forget()
messages = [say("system", "s"), say("user", "old"), say("assistant", "old answer")]
rewind.mark(messages, "next")
messages += [say("user", "next"), say("assistant", "...")]
# Compaction rewrites the early part of the list in the middle of a turn.
messages[:] = [say("system", "s"), say("user", "[summary]"), say("assistant", "...")]
rewind.rewind(messages, 1)
check("a turn that was compacted comes back uncompacted",
      messages == [say("system", "s"), say("user", "old"), say("assistant", "old answer")],
      str(messages))

rewind.forget()
for n in range(rewind.KEEP + 5):
    rewind.mark([say("system", "s")], f"p{n}")
check(f"only the last {rewind.KEEP} are kept", rewind.available() == rewind.KEEP)
rewind.forget()
check("and forget drops them all", rewind.available() == 0)

print("\n--- the command ---")


def run(arg, messages, sid="sid"):
    """`app._rewind`, with what it printed."""
    import builtins
    said = []
    original = builtins.print
    builtins.print = lambda *a, **k: said.append(" ".join(str(x) for x in a))
    try:
        result = app._rewind(messages, arg, sid)
    finally:
        builtins.print = original
    return result, "\n".join(said)


messages = [say("system", "s")]
_, said = run("", messages)
check("with nothing to take back it says so", "Nothing to take back" in said, said)
rewind.mark(messages, "fix the parser")
messages += [say("user", "fix the parser"), say("assistant", "done")]
_, said = run("two", messages)
check("a count that is not a number is a usage error", "Usage: /rewind" in said, said)
_, said = run("3", messages)
check("one beyond the reach says how far it goes", "1 to 1 prompt" in said, said)
app._kept_typing = ""
_, said = run("", messages)
check("it takes the turn back", messages == [say("system", "s")], str(messages))
check("and the prompt waits in the box", app._kept_typing == "fix the parser")
app._kept_typing = ""


class Elsewhere(providers.Provider):
    name = "elsewhere"
    label = "Elsewhere"
    needs_key = False
    drives_turns = True

    def ready(self):
        return ""


saved, providers._active = providers._active, Elsewhere({"model": "x"})
try:
    rewind.mark(messages, "p")
    _, said = run("", messages)
finally:
    providers._active = saved
check("a provider that keeps its own context is not rewound behind its back",
      "Attacca keeps" in said and rewind.available() == 1, said)
rewind.forget()

print("\n--- the files stay, and are named ---")
repo = tempfile.mkdtemp(prefix="rewind-repo-")
cwd = os.getcwd()
os.chdir(repo)
try:
    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    with open("a.txt", "w") as handle:
        handle.write("a\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "start")
    git_ops._repo_root_cache.clear()
    messages = [say("system", "s")]
    rewind.mark(messages, "change a")
    with open("a.txt", "w") as handle:
        handle.write("b\n")
    git_ops.auto_commit(["a.txt"], "edit_file")
    with open("mine.txt", "w") as handle:
        handle.write("mine\n")
    git("add", "mine.txt")
    git("commit", "-q", "-m", "my own")
    messages += [say("user", "change a"), say("assistant", "changed")]
    _, said = run("", messages)
    with open("a.txt") as handle:
        content = handle.read()
finally:
    os.chdir(cwd)
check("the file is left as the turn made it", content == "b\n", content)
check("the AI commit is named, with /undo", "ai(edit_file)" in said and "/undo" in said, said)
check("and a commit the person made is not", "my own" not in said, said)
check("no commits since is an empty list, not an error",
      git_ops.ai_commits_since("") == [])
check("with no answer the files are not taken back", "Took back 0" not in said
      and "/undo takes back the newest" in said, said)

print("\n--- the files go back too, when asked ---")
from aetheris import checkpoint, config, tools, tui  # noqa: E402


def answered(reply, fn):
    real = tui.ask_the_driver
    tui.ask_the_driver = lambda *a, **k: reply
    try:
        return fn()
    finally:
        tui.ask_the_driver = real


def read(path):
    with open(path) as handle:
        return handle.read()


def write_by_tool(path, text):
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        return tools.dispatch_tool("write_file", {"filepath": path, "content": text})


config.AUTO_ALLOW = True
repo = tempfile.mkdtemp(prefix="rewind-files-")
os.chdir(repo)
try:
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                              text=True).stdout
    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    with open("a.txt", "w") as handle:
        handle.write("a\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "start")
    git_ops._repo_root_cache.clear()
    start = git("rev-parse", "--short", "HEAD").strip()
    messages = [say("system", "s")]
    rewind.mark(messages, "two changes")
    write_by_tool("a.txt", "changed\n")
    write_by_tool("new.txt", "new\n")
    messages += [say("user", "two changes"), say("assistant", "done")]
    _, said = answered("y", lambda: run("", messages))
    check("both AI commits are taken back", "Took back 2 of 2" in said, said)
    check("and the files are as they were", read("a.txt") == "a\n"
          and not os.path.exists("new.txt"), str(os.listdir(".")))
    check("and HEAD is where the turn began",
          git("rev-parse", "--short", "HEAD").strip() == start)

    rewind.mark(messages, "edit then I edit")
    write_by_tool("a.txt", "ai\n")
    with open("a.txt", "w") as handle:
        handle.write("mine since\n")
    messages += [say("user", "edit then I edit"), say("assistant", "done")]
    _, said = answered("y", lambda: run("", messages))
    check("a file changed since is refused, not overwritten",
          read("a.txt") == "mine since\n" and "Took back 0 of 1" in said
          and "changed" in said, said)
finally:
    os.chdir(cwd)

plain = tempfile.mkdtemp(prefix="rewind-plain-")
os.chdir(plain)
try:
    git_ops._repo_root_cache.clear()
    with open("b.txt", "w") as handle:
        handle.write("before\n")
    messages = [say("system", "s")]
    write_by_tool("b.txt", "older change\n")
    rewind.mark(messages, "outside git")
    write_by_tool("b.txt", "after\n")
    messages += [say("user", "outside git"), say("assistant", "done")]
    _, said = answered("y", lambda: run("", messages))
    check("outside git the snapshot is put back", read("b.txt") == "older change\n"
          and "Took back 1 of 1" in said, said)
    check("and a change from before the point is left alone", checkpoint.available() == 1)
finally:
    os.chdir(cwd)
    config.AUTO_ALLOW = False

print("\n--- the loop marks every prompt and forgets on a new conversation ---")
source = inspect.getsource(app.main)
check("a point is taken before the prompt is added",
      0 <= source.find("rewind.mark(messages, user_input)")
      < source.find('turn = {"role": "user", "content": user_input}'))
check("/clear forgets them", "rewind.forget()" in inspect.getsource(app._cmd_clear))
check("and so does opening a saved session",
      "rewind.forget()" in inspect.getsource(app._adopt_session))


print("\n--- /rewind with no number is a list of the prompts ---")
import contextlib                     # noqa: E402
import io                             # noqa: E402
from aetheris import picker, tools    # noqa: E402


def three_turns():
    rewind.forget()
    history = [say("system", "s")]
    for prompt in ("first", "second", "third"):
        rewind.mark(history, prompt)
        history += [say("user", prompt), say("assistant", prompt.upper())]
    return history


three_turns()
check("prompts() is newest first", rewind.prompts() == ["third", "second", "first"],
      rewind.prompts())


def rewound(arg, browse_returns, can_pick=True):
    history = three_turns()
    seen = {}

    def fake_browse(question, labels, descriptions=None, input=None, output=None, enter=""):
        seen.update(labels=list(labels), enter=enter)
        return browse_returns

    real = (tools._can_pick, picker.browse)
    tools._can_pick, picker.browse = (lambda: can_pick), fake_browse
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            app._rewind(history, arg, None)
    finally:
        tools._can_pick, picker.browse = real
        app._kept_typing = ""
    return [m["content"] for m in history if m["role"] == "user"], seen


left, _ = rewound("²", None)
check("/rewind ² is a usage error, not a crash", left == ["first", "second", "third"], left)

left, seen = rewound("", 1)
check("the list is the prompts, newest first", seen.get("labels") == ["third", "second", "first"],
      seen.get("labels"))
check("Enter on the second goes back to before it", left == ["first"], left)
check("the keys say what Enter does", "back" in seen.get("enter", ""), seen.get("enter"))
left, seen = rewound("", None)
check("Esc takes nothing back", left == ["first", "second", "third"], left)
left, seen = rewound("2", 0)
check("/rewind 2 still takes two back without a list", "labels" not in seen and left == ["first"],
      (seen, left))
left, seen = rewound("", 0, can_pick=False)
check("with no terminal /rewind takes back one, as before",
      "labels" not in seen and left == ["first", "second"], (seen, left))
rewind.forget()
history = [say("system", "s")]
rewind.mark(history, "only")
history += [say("user", "only")]
real = (tools._can_pick, picker.browse)
tools._can_pick, picker.browse = (lambda: True), (lambda *a, **k: failures.append("listed one"))
try:
    with contextlib.redirect_stdout(io.StringIO()):
        app._rewind(history, "", None)
finally:
    tools._can_pick, picker.browse = real
    app._kept_typing = ""
check("one prompt to take back needs no list", [m["role"] for m in history] == ["system"],
      history)

print("\n--- after a branch switch, another branch's AI commits are not 'since' ---")
branchy = tempfile.mkdtemp(prefix="rewind-branch-")
os.chdir(branchy)
try:
    def bgit(*args, env=None):
        return subprocess.run(["git", *args], cwd=branchy, check=True, capture_output=True,
                              text=True, env=env).stdout.strip()
    bgit("init", "-q", "-b", "main")
    bgit("config", "user.email", "t@example.com")
    bgit("config", "user.name", "t")
    with open("base.txt", "w") as handle:
        handle.write("base\n")
    bgit("add", "base.txt")
    bgit("commit", "-q", "-m", "base")
    bgit("checkout", "-q", "-b", "feat")
    with open("x.txt", "w") as handle:
        handle.write("x\n")
    bgit("add", "x.txt")
    bgit("commit", "-q", "-m", "ai(write_file): x.txt",       # made yesterday, elsewhere
         env={**os.environ, "GIT_COMMITTER_DATE": "2000-01-01T00:00:00"})
    bgit("checkout", "-q", "main")
    point = bgit("rev-parse", "HEAD")          # where the rewind point was taken
    point_ns = __import__("time").time_ns()
    bgit("checkout", "-q", "feat")             # then the person switched branch
    git_ops._repo_root_cache.clear()
    since = git_ops.ai_commits_since(point, point_ns)
    undone, _ = app._take_back_files(point, point_ns)
    survived = os.path.exists("x.txt")
finally:
    os.chdir(cwd)
check("an AI commit that is not on top of the point is not listed", since == [], since)
check("and /rewind does not undo it", undone == 0 and survived, (undone, survived))


print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("rewind checks passed")
