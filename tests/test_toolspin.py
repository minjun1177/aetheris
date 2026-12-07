"""The tool spinner: drawn only for a slow tool, gone before the tool prints,
and never drawn where nobody is watching a terminal."""
import io
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False

from aetheris import toolspin

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


class Terminal(io.StringIO):
    def isatty(self):
        return True


def under(stream, tool, body, arguments=None):
    real = sys.stdout
    sys.stdout = stream
    try:
        with toolspin.running(tool, arguments or {}):
            body()
    finally:
        after = sys.stdout
        sys.stdout = real
    return after


screen = Terminal()
after = under(screen, "run_cmd", lambda: time.sleep(0.6), {"command": "make test"})
drawn = screen.getvalue()
check("a slow tool gets frames", "Running" in drawn and "make test" in drawn, repr(drawn[:80]))
check("its own kind of frame", any(f in drawn for f in toolspin.KINDS["run"][1]))
check("and the line is cleared at the end", drawn.endswith("\r\x1b[K"), repr(drawn[-12:]))
check("stdout is given back", after is screen)

screen = Terminal()
under(screen, "read_file", lambda: time.sleep(0.05), {"filepath": "a.py"})
check("a fast tool draws nothing", screen.getvalue() == "", repr(screen.getvalue()))

screen = Terminal()


def talks():
    time.sleep(0.45)
    print("Allow? [y/n]")
    time.sleep(0.4)


under(screen, "write_file", talks, {"filepath": "a.py"})
text = screen.getvalue()
before, _, rest = text.partition("Allow? [y/n]")
check("the tool's own output stops it", "Writing" in before and "Writing" not in rest, repr(text[-60:]))
check("with the line cleared first", before.endswith("\r\x1b[K"), repr(before[-12:]))

pipe = io.StringIO()
under(pipe, "run_cmd", lambda: time.sleep(0.5))
check("nothing is drawn into a pipe", pipe.getvalue() == "")

screen = Terminal()
under(screen, "get_user_input", lambda: time.sleep(0.5))
check("a question to the person gets no spinner", screen.getvalue() == "")

screen = Terminal()
result = []
worker = threading.Thread(target=lambda: result.append(under(screen, "run_cmd", lambda: time.sleep(0.5))))
real = sys.stdout
worker.start()
worker.join()
sys.stdout = real
check("off the main thread it stays out of the way", screen.getvalue() == "")

check("every tool has a kind", toolspin.kind_of("mcp__x__y") == "other"
      and toolspin.kind_of("search_web") == "search")

print("\n--- one row, measured in cells ---")
import re  # noqa: E402
config._WIDTH_OVERRIDE = 60
spinner = toolspin._Spinner(io.StringIO(), "Working", ("◐",), "echo " + "한국어테스트" * 12)
shown = re.sub(r"\033\[[0-9;]*[A-Za-z]|\r", "", spinner._line("◐"))
cells = sum(config.cell_width(char) for char in shown)
check("a Hangul command fits the row, so the next frame redraws it", cells <= 60,
      f"{cells} cells: {shown!r}")
check("and is cut with an ellipsis", shown.rstrip().endswith("…"), repr(shown))
config._WIDTH_OVERRIDE = 0

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("tool spinner checks passed")
