"""How it looks: the colours that follow the terminal's background, and what is
drawn too dim to read."""
import io
import os
import re
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AETHERIS_HOME", tempfile.mkdtemp(prefix="looks-home-"))

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
from aetheris import tools, tui      # noqa: E402
from aetheris.config import S        # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def colour(code, ground):
    """The 24-bit colour an escape sets: the background's, or the text's."""
    found = re.search(rf"{48 if ground else 38};2;(\d+);(\d+);(\d+)", code)
    return tuple(int(part) for part in found.groups()) if found else None


def light(rgb):
    parts = [c / 255 / 12.92 if c / 255 <= 0.03928 else ((c / 255 + 0.055) / 1.055) ** 2.4
             for c in rgb]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]


def contrast(a, b):
    low, high = sorted((light(a), light(b)))
    return (high + 0.05) / (low + 0.05)


# ---------------------------------------------------------------------------
print("--- the terminal is asked whether its background is light ---")

DEVICE = b"\x1b[?62;22c"          # what every terminal answers to `\033[c`


class Fd(io.StringIO):
    """A stream on a real descriptor, as `sys.stdin` and `sys.stdout` are."""

    def __init__(self, fd):
        super().__init__()
        self.fd = fd

    def fileno(self):
        return self.fd

    def isatty(self):
        return True

    def write(self, text):
        return os.write(self.fd, text.encode())


def ask(*answers, before=b"", colorfgbg=None):
    """(said light, seconds, still echoing) against a terminal that sends `answers`."""
    import pty
    import termios
    master, slave = pty.openpty()

    def terminal():
        asked = b""
        while b"\x1b[c" not in asked:
            asked += os.read(master, 100)
        for piece in answers:
            os.write(master, piece)
            time.sleep(0.05)

    if before:
        os.write(master, before)
    threading.Thread(target=terminal, daemon=True).start()
    real = sys.stdin, sys.stdout, os.environ.pop("COLORFGBG", None)
    if colorfgbg is not None:
        os.environ["COLORFGBG"] = colorfgbg
    sys.stdin = sys.stdout = Fd(slave)
    started = time.monotonic()
    try:
        said = tui.light_background()
    finally:
        sys.stdin, sys.stdout = real[:2]
        os.environ.pop("COLORFGBG", None)
        if real[2] is not None:
            os.environ["COLORFGBG"] = real[2]
    echoing = bool(termios.tcgetattr(slave)[3] & termios.ECHO)
    return said, time.monotonic() - started, echoing


if config.CURRENT_OS == "Windows":
    print("  [skip] no pty here")
else:
    check("a white terminal is light",
          ask(b"\x1b]11;rgb:ffff/ffff/ffff\x1b\\" + DEVICE)[0] is True)
    check("a dark one is not",
          ask(b"\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\" + DEVICE)[0] is False)
    check("two digits a colour, ended by a bell, in pieces",
          ask(b"\x1b]11;rg", b"b:fd/f6/e3\x07\x1b[?6", b"2c")[0] is True)
    said, took, echoing = ask(DEVICE)
    check("a terminal that does not say is taken as dark, without a wait",
          said is False and took < 0.7, f"{took:.2f}s")
    check("and its settings are put back", echoing)
    check("one that says nothing at all does not hold the start",
          ask()[0] is False and ask()[1] < 2)
    check("COLORFGBG is believed where the terminal does not say",
          ask(DEVICE, colorfgbg="0;15")[0] is True
          and ask(DEVICE, colorfgbg="0;default;7")[0] is True
          and ask(DEVICE, colorfgbg="15;0")[0] is False
          and ask(DEVICE, colorfgbg="nonsense")[0] is False)
    check("but not against what the terminal says",
          ask(b"\x1b]11;rgb:0000/0000/0000\x07" + DEVICE, colorfgbg="0;15")[0] is False)
    tui.typed_ahead = ""
    ask(b"\x1b]11;rgb:ffff/ffff/ffff\x07" + DEVICE, before=b"hel")
    check("what was typed meanwhile is kept for the prompt, and only that",
          tui.typed_ahead == "hel", repr(tui.typed_ahead))
    tui.typed_ahead = ""

real, sys.stdout = sys.stdout, io.StringIO()
try:
    said, wrote = tui.light_background(), sys.stdout.getvalue()
finally:
    sys.stdout = real
check("a pipe is not asked", said is False and wrote == "", repr(wrote))

# ---------------------------------------------------------------------------
print("\n--- a diff reads on either background ---")
BEFORE = {"DEL_BG": (122, 41, 54), "ADD_BG": (34, 92, 43)}      # one pair for both, once


def rows_of(sign, bg, word):
    return tools._diff_row(2, sign, f"a {word}b{bg}", 1, bg, 40)


def diff_reads(name):
    for row, word in (("DEL_BG", "DEL_WORD"), ("ADD_BG", "ADD_WORD")):
        for code in (row, word):
            value = getattr(S, code)
            text, ground = colour(value, False), colour(value, True)
            check(f"{name}: text on {code} has a colour of its own, 4.5:1 or better",
                  text is not None and contrast(text, ground) >= 4.5, repr(value))
        check(f"{name}: {word} stands out from its row",
              contrast(colour(getattr(S, row), True), colour(getattr(S, word), True)) >= 1.25)
    drawn = rows_of("-", S.DEL_BG, S.DEL_WORD)[0] + rows_of("+", S.ADD_BG, S.ADD_WORD)[0]
    check(f"{name}: the number and sign of a changed line are marked like its words",
          f"{S.DEL_WORD}2 - " in drawn and f"{S.ADD_WORD}2 + " in drawn, repr(drawn))


diff_reads("dark")
check("dark: the rows are darker than they were",
      all(light(colour(getattr(S, name), True)) < light(was) for name, was in BEFORE.items()))
names = [name for name in vars(S) if name.isupper()]
saved = {name: getattr(S, name) for name in names}
config.use_light_background()
try:
    diff_reads("light")
    check("light: the rows are near white",
          all(light(colour(getattr(S, name), True)) > 0.7 for name in BEFORE))
finally:
    for name in names:
        setattr(S, name, saved[name])

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("looks checks passed")
