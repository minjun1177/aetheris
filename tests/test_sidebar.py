"""The panel on the right: when it is shown, and which sections it carries.

What is checked: it opens only on a terminal wider than 120 columns, as
opencode's does, and narrows the transcript by its width; the todo and
sub-agent sections are absent until there is something to list, and appear
when there is.
"""
import os
import sys
import tempfile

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
check("no todo section without items", not any(t.startswith("Todo") for t in empty), str(empty))
check("no sub-agent section without one at work",
      not any(t.startswith("Sub-agents") for t in empty), str(empty))
check("the context section is always there", "Context" in empty)

config.TODOS = [{"text": "read the parser", "done": True}, {"text": "fix the bug", "done": False}]
listed = shown()
check("a todo section once there are items", "Todo  1/2" in listed, str(listed))
check("its items listed", "✓ read the parser" in listed and "○ fix the bug" in listed)

sidebar.attacca_agent("k1", "look around", "running")
working = shown()
check("a sub-agent section while one works", "Sub-agents  1" in working, str(working))
sidebar.attacca_agent("k1", "look around", "done")
check("gone again when it is over", not any(t.startswith("Sub-agents") for t in shown()))

print("--- taken off once it no longer fits ---")
sidebar._size = lambda: os.terminal_size((121, 3))
sidebar.paint()
sidebar._size = lambda: os.terminal_size((120, 3))
gone = sidebar.withdraw()
check("erased where it was drawn, on every row",
      all(f"\033[{row};80H\033[K" in gone for row in (1, 2, 3)), repr(gone))
check("only once", sidebar.withdraw() == "")

print()
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("all passed")
