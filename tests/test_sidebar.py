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
real_capable, config.sidebar_capable = config.sidebar_capable, lambda: True      # a tty is not needed to ask about a size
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

print("--- sections of the person's own ---")
import time                                     # noqa: E402
from aetheris import statusline                 # noqa: E402

PY = f'"{sys.executable}"'
own_dir = tempfile.mkdtemp(prefix="sidebar-own-")
came_from = os.getcwd()
os.chdir(own_dir)


def write(name, text):
    with open(name, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def own(sections, until=None, seconds=8.0):
    """The panel's rows with only these sections, once `until` is among them."""
    config.SIDEBAR_CUSTOM = config._own_sections(sections)
    config.SIDEBAR_SECTIONS = list(config.SIDEBAR_CUSTOM)
    sidebar._own.clear()
    return again(until, seconds)


def again(until=None, seconds=8.0):
    ends = time.monotonic() + seconds
    while True:
        rows = [text for text in shown()[2:-1] if text]
        if until is None or any(until in row for row in rows) or time.monotonic() > ends:
            return rows
        time.sleep(0.02)


numbers = "".join(f"line {n}\n" for n in range(1, 21))
check("text, under its name as it was written",
      own({"Note": {"text": "ship it\nby Friday"}}) == ["Note", "ship it", "by Friday"], str(again()))
check("ten lines unless told otherwise",
      own({"n": {"text": numbers}}) == ["n"] + [f"line {n}" for n in range(1, 11)], str(again()))
write("list.md", numbers)
check("a file of the working folder, from its start",
      own({"f": {"file": "list.md", "lines": 2}}, "line 2") == ["f", "line 1", "line 2"], str(again()))
check("or from its end",
      own({"f": {"file": "list.md", "lines": 2, "from": "end"}}, "line 20")
      == ["f", "line 19", "line 20"], str(again()))
sidebar._own["f"]["due"] = 0.0
write("list.md", numbers + "line 21\n\n")
check("read again when it is due", again("line 21") == ["f", "line 20", "line 21"], str(again()))
write("big.log", "x" * 300_000 + "\n" + numbers)
check("only the end of a long file is read for its end",
      own({"f": {"file": "big.log", "lines": 1, "from": "end"}}, "line") == ["f", "line 20"], str(again()))
own({"f": {"file": "not-there.md"}, "t": {"text": "here"}})
time.sleep(0.3)
check("a file that is not there hides its section",
      again() == ["t", "here"] and sidebar._own["f"]["due"] > 0, str(again()))
write("many.py", "for n in range(30000):\n    print(n)\n")
check("the end of a command's long output is its end",
      own({"c": {"command": f"{PY} many.py", "from": "end", "lines": 1}}, "9") == ["c", "29999"], str(again()))
check("a folder is said not to be a file",
      any("not a file" in row for row in own({"f": {"file": "."}}, "not a file")), str(again()))
if hasattr(os, "mkfifo"):
    os.mkfifo("pipe")
    check("and so is a pipe, which would never end",
          any("not a file" in row for row in own({"f": {"file": "pipe"}}, "not a file")), str(again()))

write("show.py", "import json, sys\nd = json.load(sys.stdin)\nprint(d['version'])\n"
                 "print('\\x1b[31mred\\x1b[0m\\x1b[2J')\n")
rows = own({"c": {"command": f"{PY} show.py"}}, "red")
check("a command gets the session, and every line it prints is shown, without its colours",
      rows == ["c", statusline.__version__, "red"], str(rows))
check("one that fails says how", "✗ exited 3" in own({"c": {"command": f'{PY} -c "raise SystemExit(3)"',
                                                          "every": 600}}, "exited"), str(again()))
check("and is tried again soon, not in ten minutes",
      sidebar._own["c"]["due"] - time.monotonic() <= 30)
write("count.py", "open('runs', 'a').write('x')\nprint('ran')\n")
own({"c": {"command": f"{PY} count.py", "every": 600}}, "ran")
for _ in range(20):
    shown()
time.sleep(0.3)
check("it runs once until it is due again, however often the panel is drawn",
      open("runs").read() == "x", open("runs").read())
write("odd.txt", "a\u009b2Jb\u202ec\n")
rows = own({"f": {"file": "odd.txt"}}, "b")
check("no control character reaches the terminal, the 8-bit ones and the bidi ones too",
      rows == ["f", "a\u009b2Jb\u202ec"] and not set("\u009b\u202e") & set(sidebar._clip(rows[1], 30)), str(rows))
frame = sidebar.paint()
check("a row wider than it was counted does not run on into the next",
      frame.index("\033[?7l") < frame.index("a 2Jb") < frame.index("\033[?7h"))
with open("long.log", "wb") as handle:
    handle.write(b"x" * 70_000 + b"\n")
check("a last line longer than what is read is shown, not taken for a half",
      own({"f": {"file": "long.log", "from": "end"}}, "xxx")[1:] != [], str(again())[:80])
check("no more than that is read of it", len(sidebar._own_file("long.log", True)) <= statusline.OUTPUT_BYTES)
with open("wide.txt", "w", encoding="utf-16") as handle:
    handle.write("안녕\n")
check("a file PowerShell wrote is read", own({"f": {"file": "wide.txt"}}, "안녕") == ["f", "안녕"], str(again()))
outside = tempfile.mkdtemp(prefix="sidebar-outside-")
with open(os.path.join(outside, "key"), "w") as handle:
    handle.write("PRIVATE")
try:
    os.symlink(os.path.join(outside, "key"), "TODO.md")
    linked = True
except (OSError, NotImplementedError):
    linked = False              # Windows without the privilege to make one
if linked:
    rows = own({"f": {"file": "TODO.md"}}, "folder")
    check("a link that came with the project does not lead out of it",
          "PRIVATE" not in str(rows) and "out of this folder" in str(rows), str(rows))
    check("a path the person wrote out themselves does",
          own({"f": {"file": os.path.join(outside, "key")}}, "PRIVATE") == ["f", "PRIVATE"]
          and own({"f": {"file": os.path.relpath(os.path.join(outside, "key"))}}, "PRIVATE")
          == ["f", "PRIVATE"], str(again()))
if linked:
    check("a link of the person's own, named in full, is followed",
          own({"f": {"file": os.path.join(os.getcwd(), "TODO.md")}}, "PRIVATE") == ["f", "PRIVATE"], str(again()))
if os.name != "nt":
    here, gone = os.getcwd(), tempfile.mkdtemp()
    os.chdir(gone)
    os.rmdir(gone)
    try:
        read = sidebar._own_file(os.path.join(outside, "key"), False), sidebar._own_file("TODO.md", False)
    except Exception as error:
        read = repr(error)
    os.chdir(here)
    check("with the working folder gone a full path is still read, and a relative one is not there",
          read == ("PRIVATE", ""), str(read))
started = time.monotonic()
own({"c": {"command": f'{PY} -c "import time; time.sleep(3)"'}})
check("drawing does not wait for it", time.monotonic() - started < 1)
write("endless.py", "while True:\n    print('again')\n")
started = time.monotonic()
rows = own({"c": {"command": f"{PY} endless.py", "lines": 1}}, "again", 9)
check("an endless output is cut off, not collected",
      rows == ["c", "again"] and time.monotonic() - started < 6, f"{rows} {time.monotonic() - started:.1f}s")
check("a wrong entry says so in its place and leaves the others",
      own({"bad": {"file": 3}, "good": {"text": "here"}}) == ["bad", "✗ file is not text", "good", "here"],
      str(again()))
own({"bad": {"file": 3}, "c": {"command": f'{PY} -c "raise SystemExit(3)"'}}, "exited")
check("both in the colour every other failure has",
      {style for style, text in sidebar.lines(80, 39) if text.startswith("✗")} == {config.S.ERR})
from aetheris import doctor                      # noqa: E402
said = [line for line in doctor._sidebar() if line.status != "ok"]
check("/doctor names the command that fails, as it does the status line's",
      [line.detail for line in said] == ["bad: file is not text", "c: exited 3"], str(said))
own({"bad": {"file": 3}})
check("nor does it call one that is written wrong all right",
      [line.status for line in doctor._sidebar()] == ["warn"], str(doctor._sidebar()))
own({"t": {"text": "x"}})
check("and has nothing against one that works", [line.status for line in doctor._sidebar()] == ["ok"])
config.SIDEBAR_CUSTOM = {}
config.SIDEBAR_SECTIONS = config.defaults()["SIDEBAR_SECTIONS"]
os.chdir(came_from)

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

print("\n--- which terminals can be drawn on ---")
kept = config.CURRENT_OS, os.isatty, config._console_window, dict(os.environ)
os.isatty = lambda fd: True
os.environ.pop("TERM", None)
os.environ.pop("WT_SESSION", None)
for system, window, session, wanted, label in (
        ("Windows", "ConsoleWindowClass", "", False, "not the old Windows console"),
        ("Windows", "PseudoConsoleWindow", "", True,
         "Windows Terminal opened as the default terminal, which then sets no WT_SESSION"),
        ("Windows", "", "abc", True, "Windows Terminal that says so"),
        ("Windows", "", "", False, "not where neither is known"),
        ("Linux", "", "", True, "any other terminal")):
    config.CURRENT_OS, config._console_window = system, lambda window=window: window
    os.environ.pop("WT_SESSION", None)
    if session:
        os.environ["WT_SESSION"] = session
    check(label, real_capable() == wanted)
config.CURRENT_OS, os.isatty, config._console_window = kept[:3]
os.environ.clear()
os.environ.update(kept[3])
check("asking what the console's window is never fails", isinstance(config._console_window(), str),
      repr(config._console_window()))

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
