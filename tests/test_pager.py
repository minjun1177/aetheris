"""Long output scrolls in a viewer instead of off the top of the screen.

`picker.Pager` is the viewer's state, moved by key names like `Picker`;
`picker.render_page` draws it. A report command taller than the terminal
opens in it and leaves one line behind; `/sessions` and `/rewind` are arrow
lists; `!` output shows its first lines; and a completion menu that pushed
the screen up has it drawn again when it closes.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="pager-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.CLAUDE_COMPAT = False

from aetheris import picker          # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def text_of(fragments):
    return "".join(f[1] for f in fragments)


def pressed(text, height, *keys, width=80):
    p = picker.Pager(text)
    picker.render_page(p, "T", width, height)      # a drawing tells it the page size
    for key in keys:
        p.press(key)
    return p


HUNDRED = "\n".join(f"line {i}" for i in range(1, 101))

print("--- Pager ---")
body = 12 - 3                       # title row, blank row, footer row
p = pressed(HUNDRED, 12, "pagedown")
check("PgDn moves a page", p.top == body, p.top)
p = pressed(HUNDRED, 12, "space")
check("Space moves a page too", p.top == body, p.top)
p = pressed(HUNDRED, 12, "pagedown", "pageup")
check("PgUp moves back a page", p.top == 0, p.top)
p = pressed(HUNDRED, 12, "down", "down", "up")
check("arrows move a line", p.top == 1, p.top)
p = pressed(HUNDRED, 12, "end")
check("End shows the last page", p.top == 100 - body, p.top)
p = pressed(HUNDRED, 12, "end", "down", "pagedown")
check("and nothing goes past it", p.top == 100 - body, p.top)
p = pressed(HUNDRED, 12, "end", "home")
check("Home goes back to the top", p.top == 0, p.top)
p = pressed(HUNDRED, 12, "up")
check("nothing goes above the top", p.top == 0, p.top)
for key in ("q", "escape", "enter"):
    p = pressed(HUNDRED, 12, key)
    check(f"{key} closes it", p.done)
p = pressed(HUNDRED, 12, "x")
check("another key does not", not p.done)

shown = text_of(picker.render_page(pressed(HUNDRED, 12), "/help", 80, 12))
check("the title is drawn", "/help" in shown, shown[:40])
check("the first page is drawn", "line 1\n" in shown and "line 9" in shown and "line 10" not in shown)
check("the footer says where it is", "lines 1-9 / 100" in shown, shown[-80:])
check("and how to leave", "q/Esc close" in shown)
narrow = text_of(picker.render_page(pressed(HUNDRED, 12), "/help", 30, 12))
check("a narrow terminal still shows how to leave", "q/Esc close" in narrow, narrow[-40:])
check("it is as tall as asked", shown.count("\n") == 11, shown.count("\n"))

wide = "가" * 15                          # 30 cells
rows = picker.Pager(wide).rows(20)
check("a wide line wraps by cells", len(rows) == 2, len(rows))
from prompt_toolkit.formatted_text import fragment_list_width   # noqa: E402
check("no row is wider than the width", all(fragment_list_width(r) <= 20 for r in rows),
      [fragment_list_width(r) for r in rows])
check("and no character is lost", "".join(text_of(r) for r in rows) == wide)

coloured = picker.Pager("\x1b[31mred\x1b[0m plain").rows(80)
check("colours are kept, not printed as escapes",
      text_of(coloured[0]) == "red plain" and any("ansired" in f[0] for f in coloured[0]),
      coloured)

check("a narrow key line drops whole entries, not half a word",
      picker._fit_keys("  q/Esc close · lines 1-9 / 99 · ↑↓ PgUp/PgDn Home/End", 34)
      == "  q/Esc close · lines 1-9 / 99")
crlf = picker.Pager("CRLF a\r\nCRLF b\r\n").rows(80)
check("a CRLF line is shown, not blanked", [text_of(r) for r in crlf] == ["CRLF a", "CRLF b"],
      [text_of(r) for r in crlf])
check("a spinner's overdraw still keeps its last frame",
      [text_of(r) for r in picker.Pager("a\rb\rdone").rows(80)] == ["done"])
odd = picker.Pager("\x1b[?25lhidden\x1b[?25h \x1b]0;title\x07x\x07\x00").rows(80)
check("other escapes and controls are dropped, not printed",
      [text_of(r) for r in odd] == ["hidden x"], [text_of(r) for r in odd])

p = picker.Pager(HUNDRED)
picker.render_page(p, "T", 80, 12)
p.press("end")
picker.render_page(p, "T", 80, 40)       # a taller window: the end still fits
check("a resize keeps the view inside the text", p.top == 100 - (40 - 3), p.top)

from prompt_toolkit.input import create_pipe_input     # noqa: E402
from prompt_toolkit.output import DummyOutput           # noqa: E402
with create_pipe_input() as typed:
    typed.send_text(" \x1b[6~q")                        # Space, PgDn, then q
    picker.page("T", HUNDRED, input=typed, output=DummyOutput())
check("page() runs on a terminal and q closes it", True)

print("\n--- report commands ---")
import contextlib                     # noqa: E402
import io                             # noqa: E402
from aetheris import app, tools, tui  # noqa: E402

paged = []


def fake_page(title, text, input=None, output=None):
    paged.append((title, text))


def run_paged(cmd, lines, can_pick=True, height=20, page=fake_page, fail_inside=False):
    """What `cmd` leaves on stdout when its handler prints `lines` lines."""
    paged.clear()
    real = (tools._can_pick, tui.th, picker.page)
    tools._can_pick, tui.th, picker.page = (lambda: can_pick), (lambda: height), page
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            try:
                with app._paged_output(cmd):
                    for i in range(lines):
                        print(f"row {i}")
                    if fail_inside:
                        raise ValueError("boom")
            except ValueError:
                pass
    finally:
        tools._can_pick, tui.th, picker.page = real
    return out.getvalue()


left = run_paged("/help all", 40)
check("a tall one opens in the viewer", len(paged) == 1 and paged[0][1].count("row ") == 40,
      paged[:1] and paged[0][0])
check("titled with the command", paged and paged[0][0] == "/help", paged and paged[0][0])
check("and leaves one line behind", "row " not in left and "/help: 40 lines - closed" in left,
      repr(left))
left = run_paged("/help", 5)
check("one that fits is printed as before", not paged and left.count("row ") == 5, repr(left))
left = run_paged("/help", 40, can_pick=False)
check("with no terminal it is printed as before", not paged and left.count("row ") == 40)
left = run_paged("/skills", 40)
check("/skills keeps its own list", not paged and left.count("row ") == 40)
left = run_paged("/mcp login x", 40)
check("a sub-command that asks is never held back", not paged and left.count("row ") == 40)
left = run_paged("/clear", 40)
check("a command that is not a report is not touched", not paged and left.count("row ") == 40)
left = run_paged("/system", 40)
check("/system is one of them", len(paged) == 1)


def broken_page(title, text, input=None, output=None):
    raise RuntimeError("no terminal")


left = run_paged("/diff", 40, page=broken_page)
check("a viewer that cannot open prints it all", left.count("row ") == 40, repr(left[:60]))
left = run_paged("/diff", 3, fail_inside=True)
check("what was printed before an error is not lost", left.count("row ") == 3, repr(left))
long_line = "x" * 500
paged.clear()
real = (tools._can_pick, tui.th, tui.tw, picker.page)
tools._can_pick, tui.th, tui.tw, picker.page = (lambda: True), (lambda: 20), (lambda: 50), fake_page
try:
    with contextlib.redirect_stdout(io.StringIO()):
        with app._paged_output("/system"):
            for _ in range(3):
                print(long_line)
finally:
    tools._can_pick, tui.th, tui.tw, picker.page = real
check("wrapped rows count, not just line breaks", len(paged) == 1)

print("\n--- /sessions ---")
from aetheris import connect          # noqa: E402

TWENTY = [(f"id{i}", f"title {i}", f"meta {i}") for i in range(20)]


def pick_session(browse_returns, can_pick=True, query="", asked=None):
    seen = {}

    def fake_browse(question, labels, descriptions=None, input=None, output=None, enter=""):
        seen.update(question=question, labels=list(labels), enter=enter)
        return browse_returns

    def fake_ask(*args, **kwargs):
        seen["asked"] = True
        return asked or ""

    real = (tools._can_pick, picker.browse, app.list_sessions, app.search_sessions, connect._ask)
    tools._can_pick, picker.browse = (lambda: can_pick), fake_browse
    app.list_sessions = lambda: TWENTY
    app.search_sessions = lambda q: [r for r in TWENTY if q in r[1]]
    connect._ask = fake_ask
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return app._pick_session("id3", query), seen
    finally:
        (tools._can_pick, picker.browse, app.list_sessions, app.search_sessions,
         connect._ask) = real


picked, seen = pick_session(17)
check("every session is in the list, not just 15", len(seen.get("labels", [])) == 20,
      len(seen.get("labels", [])))
check("Enter opens the one under the cursor", picked == "id17", picked)
check("the current one is marked", "current" in seen["labels"][3], seen["labels"][3])
check("the keys say what Enter does", seen.get("enter") == "opens it", seen.get("enter"))
picked, seen = pick_session(None)
check("Esc stays", picked == "", picked)
picked, seen = pick_session(0, query="title 1")
check("words narrow the list first", len(seen["labels"]) == 11 and picked == "id1",
      (len(seen["labels"]), picked))
picked, seen = pick_session(0, can_pick=False, asked="2")
check("with no terminal it asks for a number as before",
      seen.get("asked") and "labels" not in seen and picked == "id1", (seen, picked))

print("\n--- ! output ---")
from aetheris import transcript       # noqa: E402


def shown_result(result, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), transcript.paused():
        tui._fmt_tool_result("ls", result, **kwargs)
    return out.getvalue()


twelve = "\n".join(f"file{i}" for i in range(1, 13))
left = shown_result(twelve, max_lines=5)
check("the first 5 lines are shown", "file5" in left and "file6" not in left, left)
check("and what was left out is counted", "… 7 more lines · Ctrl+O shows all of it" in left, left)
left = shown_result("a\nb\nc", max_lines=5)
check("a short one is shown whole, with no footer", "more line" not in left and "c" in left, left)
left = shown_result(twelve)
check("the model's tool results are unchanged", "file12" in left and "more line" not in left)
long_run = "\n".join("y" * 300 for _ in range(8))
left = shown_result(long_run, max_lines=5)
check("a line that wraps still counts as one", left.count("y" * 10) >= 5 and "3 more lines" in left,
      left[-120:])
source = open(os.path.join(ROOT, "aetheris", "app.py"), encoding="utf-8").read()
check("the ! command and its replay both pass max_lines",
      source.count("_fmt_tool_result(command, output, max_lines=tui.SHELL_LINES)") == 2)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    transcript._draw("shell", "seq 12", twelve, False)
check("a loaded session draws ! output cut to 5 lines too",
      "file6" not in out.getvalue() and "7 more lines" in out.getvalue(), out.getvalue()[-200:])
out = io.StringIO()
with contextlib.redirect_stdout(out):
    transcript._draw("shell", "seq 12", twelve, True)
check("and Ctrl+O's full view still shows all of it", "file12" in out.getvalue())

print("\n--- the completion menu's band ---")
import asyncio                        # noqa: E402
import types                          # noqa: E402
from aetheris import promptkeys       # noqa: E402


def fake_app(room, height):
    screen_drawn = types.SimpleNamespace(height=height) if height else None
    renderer = types.SimpleNamespace(_min_available_height=room, _last_screen=screen_drawn)
    return types.SimpleNamespace(renderer=renderer)


check("a menu taller than the room below pushed the screen", promptkeys.pushed(fake_app(3, 10)))
check("one that fitted did not", not promptkeys.pushed(fake_app(12, 10)))
check("nothing is known before the terminal said where the cursor is",
      not promptkeys.pushed(fake_app(0, 10)))
check("or before anything was drawn", not promptkeys.pushed(fake_app(3, 0)))


def typed_sequence(wanted, pushed=True):
    """Whether the band was freed after the line asked for a menu as `wanted` says."""
    real = (config.COMPLETE_WHILE_TYPING, promptkeys.pushed)
    app._menu_freed = asyncio.Event()
    app._menu_wanted = False
    buffer = types.SimpleNamespace(complete_state=None)
    try:
        promptkeys.pushed = lambda _app: pushed
        for w in wanted:
            config.COMPLETE_WHILE_TYPING = (lambda w=w: w)
            app._close_menu_when_unwanted(buffer)
    finally:
        config.COMPLETE_WHILE_TYPING, promptkeys.pushed = real
    return app._menu_freed.is_set()


check("deleting the / after it pushed the screen frees the band",
      typed_sequence([True, False]))
check("not while the line still wants the menu", not typed_sequence([True, True]))
check("not for ordinary typing", not typed_sequence([False, False, False]))
check("not when the menu fitted", not typed_sequence([True, False], pushed=False))
transcript.expanded = True
check("not while Ctrl+O has the conversation expanded", not typed_sequence([True, False]))
transcript.expanded = False

from aetheris import screen           # noqa: E402
typed_sequence([True, False])
check("the rows on screen are kept when the band is freed", app._band_rows == screen.snapshot())

drawn = []
real = (screen.restore, app._redraw, app._size_changed)
screen.restore = lambda rows, out: drawn.append(("restore", rows))
app._redraw = lambda messages: drawn.append(("redraw", None))
try:
    app._band_rows, app._size_changed = ["row a", "row b"], (lambda: False)
    app._draw_again([])
    check("they are put back as they were - a /mode's output too, which no redraw has",
          drawn == [("restore", ["row a", "row b"])], drawn)
    check("once", app._band_rows is None)
    drawn.clear()
    app._band_rows, app._size_changed = ["row a"], (lambda: True)
    app._draw_again([])
    check("a terminal that changed size is drawn again for it", drawn == [("redraw", None)], drawn)
    drawn.clear()
    app._band_rows, app._size_changed = None, (lambda: False)
    app._draw_again([])
    check("and so is a resize with no band", drawn == [("redraw", None)], drawn)
finally:
    screen.restore, app._redraw, app._size_changed = real

print()
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("all passed")
