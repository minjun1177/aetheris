"""The approval prompt shows a diff, and can keep only some of its hunks.

The prompt and the per-hunk question are replaced with scripted answers; the
file on disk and the tool result are what is checked.
"""
import os
import sys
import tempfile

os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="hunks-home-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = False
config.GIT_AUTO_COMMIT = False
config.LINT_ON_EDIT = False

from aetheris import tools

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


BEFORE = "\n".join(f"line {n}" for n in range(1, 21)) + "\n"
AFTER = BEFORE.replace("line 2\n", "LINE TWO\n").replace("line 15\n", "LINE FIFTEEN\n")

print("--- splitting and applying ---")
hunks = tools._hunks(BEFORE, AFTER)
check("two changes far apart are two hunks", len(hunks) == 2, len(hunks))
check("keeping both is the whole change", tools._keep_hunks(BEFORE, AFTER, hunks, [True, True]) == AFTER)
check("keeping neither is the original", tools._keep_hunks(BEFORE, AFTER, hunks, [False, False]) == BEFORE)
only_second = tools._keep_hunks(BEFORE, AFTER, hunks, [False, True])
check("keeping one applies just that one",
      "line 2\n" in only_second and "LINE FIFTEEN" in only_second and "LINE TWO" not in only_second)
grown = BEFORE.replace("line 5\n", "a\nb\nc\n").replace("line 18\n", "")
g = tools._hunks(BEFORE, grown)
check("hunks that change the line count apply cleanly",
      tools._keep_hunks(BEFORE, grown, g, [True, False]) == BEFORE.replace("line 5\n", "a\nb\nc\n"))

print("\n--- through write_file ---")
os.chdir(tempfile.mkdtemp(prefix="hunks-work-"))
real_prompt, real_driver = tools._approval_prompt, tools._ask_the_driver
offered = []


def prompt(label, details, rule="", **extra):
    offered.append(extra)
    return "hunks"


answers = iter(["n", "y"])
tools._approval_prompt = prompt
tools._ask_the_driver = lambda *a, **k: next(answers)
try:
    with open("f.txt", "w", encoding="utf-8") as f:
        f.write(BEFORE)
    result = tools.dispatch_tool("write_file", {"filepath": "f.txt", "content": AFTER})
finally:
    tools._approval_prompt, tools._ask_the_driver = real_prompt, real_driver
check("choosing hunks is offered when there are several", offered == [{"hunks": True}], offered)
check("only the kept hunk is written", read("f.txt") == only_second, repr(read("f.txt")[:40]))
check("the model is told which hunk was dropped",
      "in part" in result and "hunk 1" in result and "LINE TWO" in result, result)

answers = iter(["n", "n"])
tools._approval_prompt = prompt
tools._ask_the_driver = lambda *a, **k: next(answers)
try:
    result = tools.dispatch_tool("write_file", {"filepath": "f.txt", "content": AFTER})
finally:
    tools._approval_prompt, tools._ask_the_driver = real_prompt, real_driver
check("dropping every hunk is a refusal", result.startswith("[System]") and read("f.txt") == only_second, result)

offered.clear()
tools._approval_prompt = lambda label, details, rule="", **extra: offered.append(extra) or True
try:
    tools.dispatch_tool("write_file", {"filepath": "one.txt", "content": "new\n"})
finally:
    tools._approval_prompt = real_prompt
check("a single hunk is not offered the choice", offered == [{}], offered)

print("\n--- with /automode on the diff is still shown ---")
import io                             # noqa: E402
config.AUTO_ALLOW = True
seen, real_out = io.StringIO(), sys.stdout
sys.stdout = seen
try:
    tools.dispatch_tool("write_file", {"filepath": "f.txt", "content": "brand new line\n"})
    batch = tools.dispatch_tool("multi_edit", {"edits": "f.txt\n<<<<<<< SEARCH\nbrand new line\n"
                                               "=======\nedited by batch\n>>>>>>> REPLACE"})
finally:
    sys.stdout = real_out
    config.AUTO_ALLOW = False
shown = config._TERMINAL_CODES.sub("", seen.getvalue())
check("write_file shows what it changed", "+ brand new line" in shown, shown[-300:])
check("and so does multi_edit", "+ edited by batch" in shown, batch[:200])

print("\n--- how the diff looks ---")
seen = io.StringIO()
sys.stdout = seen
try:
    old, new = 'x = 1\nsay("hello world")\ny = 2\n', 'x = 1\nsay("hello there")\ny = 2\n'
    tools._show_diff("s.py", old, new, tools._hunks(old, new))
finally:
    sys.stdout = real_out
raw = seen.getvalue()
plain = config._TERMINAL_CODES.sub("", raw)
check("it says what changed and how much", "Updating s.py with 1 addition and 1 removal" in plain, plain)
check("lines carry their numbers and sign", '2 - say("hello world")' in plain
      and '2 + say("hello there")' in plain, plain)
check("removed and added rows have their colour", config.S.DEL_BG in raw and config.S.ADD_BG in raw)
check("and the changed word a stronger one, the rest not",
      f"{config.S.DEL_WORD}world" in raw and f"{config.S.ADD_WORD}there" in raw
      and f"{config.S.ADD_WORD}say" not in raw, repr(raw[-200:]))
check("no numbered row for the end of the file", not plain.rstrip().endswith("4"), plain)
check("a remote gets it as text", tools._hunk_lines(*[t.split("\n") for t in (old, new)],
                                                     tools._hunks(old, new)[0])[1] == '2 - say("hello world")')

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("hunk checks passed")
