"""The panel on the right: when it is shown, and which sections it carries.

What is checked: it opens only on a terminal wider than 120 columns, as
opencode's does, and narrows the transcript by its width; the todo and
sub-agent sections are absent until there is something to list, and appear
when there is.
"""
import atexit
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="sidebar-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="sidebar-home-")

from aetheris import config, sidebar          # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


print("--- when it is shown ---")
config.sidebar_capable = lambda: True      # a tty is not needed to ask about a size
check("not before the session lets it draw: -p and the subcommands keep the full width",
      not config.sidebar_shown(os.terminal_size((200, 40))))
config._sidebar_held = False               # as `sidebar.release` leaves it
check("not at 120 columns", not config.sidebar_shown(os.terminal_size((120, 40))))
check("at 121 columns", config.sidebar_shown(os.terminal_size((121, 40))))
check("not on a short terminal",
      not config.sidebar_shown(os.terminal_size((200, config.SIDEBAR_MIN_ROWS - 1))))
config.SIDEBAR = False
check("not when turned off", not config.sidebar_shown(os.terminal_size((200, 40))))
config.SIDEBAR = True


def shown():
    return [text for _, text in sidebar.lines(80, config.SIDEBAR_WIDTH - 3)]


print("--- sections that come and go ---")
config.TODOS = []
sidebar.RUNNING[:] = []
empty = shown()
check("no todo section without items", not any(t.startswith("Todo") for t in empty), str([t for t in empty if t]))
check("no sub-agent section without one at work",
      not any(t.startswith("Sub-agents") for t in empty), str([t for t in empty if t]))
check("the context section is always there", "Context" in empty)

config.TODOS = [{"text": "read the parser", "done": True}, {"text": "fix the bug", "done": False}]
listed = shown()
check("a todo section once there are items", "Todo  1/2" in listed, str([t for t in listed if t]))
check("its items listed", "✓ read the parser" in listed and "○ fix the bug" in listed)

sidebar.attacca_agent("k1", "look around", "running")
working = shown()
check("a sub-agent section while one works", "Sub-agents  1" in working, str([t for t in working if t]))
sidebar.attacca_agent("k1", "look around", "done")
check("gone again when it is over", not any(t.startswith("Sub-agents") for t in shown()))

print("--- what else is going on ---")
import types                                   # noqa: E402
from aetheris import background, mcp_client, shell_session   # noqa: E402

quiet = shown()
check("nothing else listed while nothing runs",
      not any(t.startswith(("Background", "Shells", "MCP", "Changed files")) for t in quiet),
      str([t for t in quiet if t]))

background._jobs["b1"] = types.SimpleNamespace(running=True, seconds=75, command="npm run dev")
background._jobs["b2"] = types.SimpleNamespace(running=False, seconds=3, command="ls")
shell_session._sessions["s1"] = types.SimpleNamespace(alive=True, age=4, command="python -i")
mcp_client._servers["docs"] = types.SimpleNamespace(name="docs", state="connected", www_authenticate="")
mcp_client._servers["mail"] = types.SimpleNamespace(name="mail", state="failed", www_authenticate="Bearer")
config.MCP_ENABLED = True
busy = shown()
check("a running background job", "Background  1" in busy and "● 1m15s  npm run dev" in busy,
      str([t for t in busy if t]))
check("a finished one is not", not any("  ls" in t for t in busy))
check("a live interactive command", "Shells  1" in busy and "$ 4s  python -i" in busy)
check("MCP servers and how each is doing",
      "MCP" in busy and "● docs  connected" in busy and "● mail  sign in" in busy)
background._jobs.clear()
shell_session._sessions.clear()
mcp_client._servers.clear()

sidebar.note_changed(["a.py", "b.py", "a.py"])
changed = shown()
check("changed files, newest first, each once",
      "Changed files  2" in changed and changed.index("a.py") < changed.index("b.py"),
      str([t for t in changed if t]))
sidebar.note_changed([f"f{n}.py" for n in range(10)])
check("a long list counted past the newest", "+4 more" in shown())
sidebar.CHANGED.clear()

print("--- the person's own choice of sections, in their order ---")
check("every section /set takes can be drawn, and no other",
      list(sidebar.SECTIONS) == list(config.defaults()["SIDEBAR_SECTIONS"]), str(list(sidebar.SECTIONS)))
config.TODOS = [{"text": "fix the bug", "done": False}]
sidebar.note_changed(["a.py"])
everything = shown()
check("all of them by default, context first",
      everything.index("Context") < everything.index("Todo  0/1") < everything.index("Changed files  1"),
      str([t for t in everything if t]))
config.SIDEBAR_SECTIONS = ["files", "todo"]
chosen = shown()
check("in the order given", chosen.index("Changed files  1") < chosen.index("Todo  0/1"),
      str([t for t in chosen if t]))
check("one left out is off", "Context" not in chosen)
check("the title and the folder stay", chosen[0] == everything[0] and chosen[-1] == everything[-1])
# Title, blank, heading, file, blank, folder: no room for the second section.
short = [text for _, text in sidebar.lines(6, config.SIDEBAR_WIDTH - 3)]
check("a short panel loses the last section, not the first",
      "Changed files  1" in short and "Todo  0/1" not in short, str(short))
config.SIDEBAR_SECTIONS = []
check("with none, the frame is still drawn", shown()[0] == everything[0] and "Context" not in shown())
config.SIDEBAR_SECTIONS = config.defaults()["SIDEBAR_SECTIONS"]
config.TODOS = []
sidebar.CHANGED.clear()

print("--- the folder at the bottom ---")
here = tempfile.mkdtemp(prefix="sidebar-repo-")
os.makedirs(os.path.join(here, ".git"))
with open(os.path.join(here, ".git", "HEAD"), "w") as f:
    f.write("ref: refs/heads/spike/sidebar\n")
os.makedirs(os.path.join(here, "sub"))
os.chdir(os.path.join(here, "sub"))
bottom = sidebar.lines(30, config.SIDEBAR_WIDTH - 3)
check("as many rows as asked for", len(bottom) == 30, str(len(bottom)))
check("the last is the folder and its branch",
      bottom[-1][1].endswith("sub:spike/sidebar"), bottom[-1][1])
crowded = sidebar.lines(3, config.SIDEBAR_WIDTH - 3)
narrow = sidebar.lines(5, 16)[-1][1]
check("a long folder loses its start, not its branch",
      narrow.startswith("…") and narrow.endswith(":spike/sidebar") and len(narrow) <= 16, narrow)
check("it stays when the panel is short", crowded[-1][1].endswith("sub:spike/sidebar"), str(crowded))
if os.name != "nt":     # Windows refuses to delete a process's working folder
    gone = tempfile.mkdtemp(prefix="sidebar-gone-")
    os.chdir(gone)
    os.rmdir(gone)
    try:
        rows, problem = sidebar.lines(10, config.SIDEBAR_WIDTH - 3), ""
    except OSError as e:
        rows, problem = [], repr(e)
    os.chdir(here)
    check("a working folder deleted under it does not make the panel raise",
          not problem and len(rows) == 10, problem)

print("--- held while startup asks ---")
from aetheris import screen                    # noqa: E402
sidebar.hold()
check("not shown while held", not config.sidebar_shown(os.terminal_size((200, 40))))
check("the transcript at the full width while held",
      config.tw() == os.get_terminal_size().columns if sys.stdout.isatty() else True)
written = []
real_out = sys.__stdout__
sys.__stdout__ = type("Out", (), {"write": lambda self, t: written.append(t), "flush": lambda self: None})()
sidebar.release()
sys.__stdout__ = real_out
check("shown again once released", config.sidebar_shown(os.terminal_size((200, 40))))
check("nothing scrolled when nothing was printed", written == [], repr(written))
sidebar.hold()
screen.ledger.feed("asked something\n")
sys.__stdout__ = type("Out", (), {"write": lambda self, t: written.append(t), "flush": lambda self: None})()
sidebar._size = lambda: os.terminal_size((200, 25))
sidebar.release()
sys.__stdout__ = real_out
check("what was printed is scrolled off first", written == ["\n" * 25 + "\033[H"], repr(written))

print("--- taken off once it no longer fits ---")
sidebar._size = lambda: os.terminal_size((121, 3))
sidebar.paint()
sidebar._size = lambda: os.terminal_size((120, 3))
gone = sidebar.withdraw()
check("erased where it was drawn, on every row",
      all(f"\033[{row};80H\033[K" in gone for row in (1, 2, 3)), repr(gone))
check("only once", sidebar.withdraw() == "")

print("--- taken off before a newline, not a second later ---")
sidebar._size = lambda: os.terminal_size((121, 3))
sidebar.paint()
sidebar._size = lambda: os.terminal_size((120, 3))
sent = []
recorder = screen.Recorder(type("T", (), {"write": lambda self, t: sent.append(t),
                                          "flush": lambda self: None})())
real_shown = config.sidebar_shown
config.sidebar_shown = lambda size=None: False
try:
    recorder.write("a line that may scroll\n")
finally:
    config.sidebar_shown = real_shown
check("the panel is erased before the text that scrolls",
      len(sent) == 2 and "\033[1;80H\033[K" in sent[0] and sent[1].startswith("a line"),
      repr(sent))

print("--- moved right when the terminal widens, and gone from where it was ---")
sidebar._size = lambda: os.terminal_size((121, 3))
sidebar.paint()
screen.ledger.feed("\nabc")                   # the cursor row holds 3 cells
sidebar._size = lambda: os.terminal_size((140, 3))
moved = sidebar.clear()
check("the old columns are erased above and below the cursor",
      "\033[1A\033[80G\033[19X" in moved and "\033[1B\033[80G\033[19X" in moved, repr(moved))
check("and on the cursor's own row, past what is written there",
      "\0338\033[80G\033[19X" in moved, repr(moved))
check("then the panel is cleared at its new place", "\033[1;99H\033[K" in moved, repr(moved))
check("only once", "\033[80G" not in sidebar.clear())
screen.ledger.feed("\n")

print("--- one row each, whatever the text ---")
for text in ("first line\nsecond line", "a\ttab", "\033[31mred"):
    row = sidebar._clip(text, 20)
    check(f"no control character reaches the panel: {text!r}",
          not any(ord(char) < 32 for char in row) and len(row) == 20, repr(row))
for text in ("한글" * 10, "ab" + "한" * 10, "😀" * 10):
    row = sidebar._clip(text, 9)
    cells = sum(config.cell_width(char) for char in row)
    check(f"a cut row of wide text fills its width exactly: {text[:4]!r}", cells == 9
          and row.rstrip().endswith("…"), f"{cells} {row!r}")

print("--- off the screen while input() waits ---")
# The terminal echoes the Enter itself: a panel left drawn scrolls off with it.
sidebar._size = lambda: os.terminal_size((121, 3))
sidebar.paint()
written = []
sys.__stdout__ = type("Out", (), {"write": lambda self, t: written.append(t), "flush": lambda self: None})()
real_shown = config.sidebar_shown
config.sidebar_shown = lambda size=None: True
try:
    with sidebar.aside():
        check("erased before the line is typed",
              len(written) == 1 and "\033[1;80H\033[K" in written[0] and "│" not in written[0],
              repr(written))
        check("a line printed meanwhile does not draw it again",
              "│" not in sidebar.around("a notice\n"))
    check("drawn again once the line is in", len(written) == 2 and "│" in written[1], repr(written))
finally:
    config.sidebar_shown = real_shown
    sys.__stdout__ = real_out

print("\n--- a gutter between the transcript and the panel ---")
real_shown = config.sidebar_shown
real_size = config.shutil.get_terminal_size
config.sidebar_shown = lambda size=None: True
config.shutil.get_terminal_size = lambda *a, **k: os.terminal_size((200, 50))
try:
    check("a frame drawn to the transcript's width stops short of the rule",
          config.tw() < 200 - config.SIDEBAR_WIDTH, config.tw())
finally:
    config.sidebar_shown = real_shown
    config.shutil.get_terminal_size = real_size

print("\n--- a panel too narrow for its footer ---")
# The footer lost one character a turn until it fitted, and at width 0 or
# less it never fitted: the app hung on every redraw, start-up included.
import threading                                # noqa: E402
done = []
worker = threading.Thread(target=lambda: done.append(sidebar.lines(30, -3)), daemon=True)
worker.start()
worker.join(5)
check("lines() returns at a width below zero", bool(done))

print()
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("all passed")
