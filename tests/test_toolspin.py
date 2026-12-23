"""The tool spinner: drawn only for a slow tool, gone before the tool prints,
and never drawn where nobody is watching a terminal."""
import io
import os
import re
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


def once_drawn(word):
    """Wait for a frame that says `word`: how soon one comes is the machine's to say."""
    give_up = time.monotonic() + 10
    while word not in screen.getvalue() and time.monotonic() < give_up:
        time.sleep(0.02)


screen = Terminal()
after = under(screen, "run_cmd", lambda: once_drawn("make test"), {"command": "make test"})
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
    once_drawn("Writing")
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

print("\n--- how long it has run, and Ctrl+B ---")
check("elapsed time reads as a person writes it",
      toolspin.elapsed(0.5) == "" and toolspin.elapsed(12.4) == "12s"
      and toolspin.elapsed(65) == "1m 05s", f"{toolspin.elapsed(65)!r}")
plain = lambda text: re.sub(r"\033\[[0-9;]*[A-Za-z]", "", text)   # noqa: E731
screen = Terminal()
under(screen, "run_cmd", lambda: time.sleep(1.3), {"command": "make test"})
check("a tool running over a second says for how long",
      re.search(r"Running[^()\n]* \(1s\)", plain(screen.getvalue())) is not None,
      repr(plain(screen.getvalue())[-80:]))
check("one that can move says Ctrl+B does it",
      "· Ctrl+B to background" in plain(screen.getvalue()))
screen = Terminal()
under(screen, "mcp__s__t", lambda: time.sleep(0.5))
check("so does an MCP call", "Ctrl+B to background" in plain(screen.getvalue()))
screen = Terminal()
under(screen, "read_file", lambda: time.sleep(0.5), {"filepath": "a.py"})
check("a tool that cannot move does not", "Ctrl+B" not in plain(screen.getvalue()))
screen = Terminal()
under(screen, "run_cmd", lambda: time.sleep(0.5), {"command": "x", "background": "true"})
check("nor a command already started in the background",
      "Ctrl+B" not in plain(screen.getvalue()))


def asks_then_works():
    time.sleep(0.4)
    print("Allow? [y/n]")
    time.sleep(1.2)           # the person reading the question
    toolspin.resume()
    time.sleep(1.3)


screen = Terminal()
under(screen, "run_cmd", asks_then_works, {"command": "make test"})
_, _, after_question = plain(screen.getvalue()).partition("Allow? [y/n]")
check("after the question is answered the spinner comes back, counting the run "
      "from the answer, not the time the question waited",
      re.search(r"Running[^()\n]* \(1s\)", after_question) is not None
      and "(2s)" not in after_question, repr(after_question[-80:]))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("tool spinner checks passed")
