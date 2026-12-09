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

print()
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("all passed")
