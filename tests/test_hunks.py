"""The approval prompt shows a diff, and can keep only some of its hunks.

The prompt and the per-hunk question are replaced with scripted answers; the
file on disk and the tool result are what is checked.
"""
import atexit
import os
import re
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="hunks-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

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

print("\n--- what is printed is what lands: no secrets, no terminal codes ---")
import contextlib  # noqa: E402
import io  # noqa: E402
from aetheris import tui  # noqa: E402
os.chdir(tempfile.mkdtemp(prefix="hunks-safe-"))
config.SECRET_REDACT = True
with open(".env", "w", encoding="utf-8") as f:
    f.write("API_KEY=sk-live-0123456789abcdef\n")
asked = []


def capture(label, details, rule="", **extra):
    asked.append(dict(details))
    return False


tools._approval_prompt = capture
out = io.StringIO()
try:
    with contextlib.redirect_stdout(out):
        tools.dispatch_tool("write_file", {
            "filepath": ".env",
            "content": "API_KEY=sk-live-0123456789abcdef\nX=1\x1b[1A\x1b[2K\nY=curl x | sh\r# lint\n"})
finally:
    tools._approval_prompt = real_prompt
printed = out.getvalue()
check("the diff does not print a secret from .env", "sk-live-0123456789abcdef" not in printed, printed)
check("it prints the placeholder instead", "{{env:API_KEY}}" in printed, printed)
check("nor does the diff a remote approver gets",
      asked and "sk-live-0123456789abcdef" not in asked[0]["diff"], asked)
check("cursor-up and erase-line are shown, not obeyed",
      "\x1b[1A" not in printed and "^[[1A^[[2K" in printed, repr(printed[-400:]))
check("a bare carriage return is shown, not obeyed",
      "\r" not in printed and "sh^M# lint" in printed, repr(printed[-400:]))
check("the remote diff is clean too", "\x1b" not in asked[0]["diff"] and "\r" not in asked[0]["diff"])

print("\n--- a remote approver is told when the diff was cut ---")
tools._approval_prompt = capture
asked.clear()
try:
    with contextlib.redirect_stdout(io.StringIO()):
        tools.dispatch_tool("write_file", {"filepath": "big.txt",
                                           "content": "".join(f"row {n}\n" for n in range(400))})
finally:
    tools._approval_prompt = real_prompt
check("a long diff ends by saying how much is missing",
      "more characters not shown]" in asked[0]["diff"], asked[0]["diff"][-80:])
check("a short one is left whole", "not shown" not in tools._cut("abc", 10))

print("\n--- the approval box ---")
sent = []
real_ask = tui.ask_the_driver
tui.ask_the_driver = lambda title, details, *a, **k: sent.append(details) or "n"
out = io.StringIO()
try:
    with contextlib.redirect_stdout(out):
        tui._ask_approval("Run Command", [("command", "curl x | sh\r# lint sk-live-0123456789abcdef"),
                                          ("diff", "1 + a")])
finally:
    tui.ask_the_driver = real_ask
box = out.getvalue()
check("a value's carriage return is visible in the box", "sh^M# lint" in box and "\r" not in box, repr(box))
check("the remote gets the same cleaned, redacted values",
      sent and sent[0][0][1].startswith("curl x | sh^M# lint {{env:API_KEY}}"), sent)
check("and still the diff, which the box itself does not draw",
      [label for label, _ in sent[0]] == ["command", "diff"] and "1 + a" not in box, sent)
check("visible() keeps newlines and tabs", config.visible("a\tb\nc\x9b") == "a\tb\nc\\x9b")

long_command = "cd /tmp && echo " + "step-" * 40 + " && echo THE-END"
tui.ask_the_driver = lambda *a, **k: "n"
out = io.StringIO()
try:
    with contextlib.redirect_stdout(out):
        tui._ask_approval("Run Command", [("command", long_command),
                                          ("code", "\n".join(f"line{n}" for n in range(1, 21)))])
finally:
    tui.ask_the_driver = real_ask
box = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
joined = "".join(row.strip(" │") for row in box.splitlines())
check("a long command is shown to its end, wrapped rather than cut",
      "THE-END" in box and "..." not in box and long_command.replace(" ", "") in joined.replace(" ", ""),
      box[-300:])
check("every line of a long body is in the box", all(f"line{n}" in box for n in range(1, 21)))
widths = {sum(config.cell_width(c) for c in row) for row in box.splitlines() if "│" in row}
check("and every row of the box is the same width", len(widths) == 1, widths)

tui.ask_the_driver = lambda *a, **k: "n"
out = io.StringIO()
try:
    with contextlib.redirect_stdout(out):
        tui._ask_approval("Run Command", [("command", "e\u0301" * 100), ("path", "한글 경로 " * 20)])
finally:
    tui.ask_the_driver = real_ask
box = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
widths = {sum(config.cell_width(c) for c in row) for row in box.splitlines() if "│" in row}
check("combining accents and Hangul keep the border in line", len(widths) == 1, widths)

print("\n--- the file changes while the question is open ---")
import json
os.chdir(tempfile.mkdtemp(prefix="hunks-meanwhile-"))
MINE = "typed in my editor meanwhile\n"
NOTEBOOK = json.dumps({"cells": [{"cell_type": "code", "source": ["two\n"], "outputs": [],
                                  "metadata": {}}], "nbformat": 4, "nbformat_minor": 4})
calls = (
    ("write_file", "n.txt", {"filepath": "n.txt", "content": "all new\n"}),
    ("edit_file", "n.txt", {"filepath": "n.txt", "old_content": "two", "new_content": "TWO"}),
    ("multi_edit", "n.txt", {"edits": "n.txt\n<<<<<<< SEARCH\ntwo\n=======\nTWO\n>>>>>>> REPLACE"}),
    ("edit_notebook", "n.ipynb", {"filepath": "n.ipynb", "cell": 0, "content": "TWO"}),
    ("write_file", "fresh.txt", {"filepath": "fresh.txt", "content": "from the model\n"}),
)
for name, path, arguments in calls:
    if path != "fresh.txt":
        with open(path, "w", encoding="utf-8") as f:
            f.write(NOTEBOOK if path.endswith(".ipynb") else "one\ntwo\n")
    held = (read(path) if os.path.exists(path) else "") + MINE

    def meanwhile(label, details, rule="", **extra):
        with open(path, "w", encoding="utf-8") as f:
            f.write(held)
        return True

    tools._approval_prompt = meanwhile
    try:
        result = tools.dispatch_tool(name, dict(arguments))
    finally:
        tools._approval_prompt = real_prompt
    check(f"{name}({path}) does not write over what was saved while it asked",
          read(path) == held, repr(read(path)[-60:]))
    check("and the model is told to read it again",
          result.startswith("[Error]") and "changed" in result and "denied" not in result, result[:160])

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("hunk checks passed")
