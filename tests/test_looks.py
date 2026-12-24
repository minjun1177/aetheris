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
    # A wait is never shorter than the whole second, so anything under it is none.
    check("a terminal that does not say is taken as dark, without a wait",
          said is False and took < 0.95, f"{took:.2f}s")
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

from aetheris import app             # noqa: E402

said, print_above = [], app._print_above
app._print_above, tui.steered[:] = said.append, ["fix the mean", "x" * 200]
try:
    sent = app._due_line()
finally:
    app._print_above = print_above
check("a line sent with Enter before the first prompt is sent, and shown",
      sent == "fix the mean\n" + "x" * 200 and len(said) == 1
      and "fix the mean" in said[0] and "x" * 100 not in said[0], str(said))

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

# ---------------------------------------------------------------------------
print("\n--- the answer's own colours ---")
from aetheris import picker, renderer   # noqa: E402

check("values are in the terminal's own text colour, so they read on any background",
      S.WHITE == "\033[39m", repr(S.WHITE))


def answer(text):
    return renderer._render_line(text, False)[0]


for ground, name in (((30, 30, 30), "dark"), ((255, 255, 255), "light")):
    if name == "light":
        config.use_light_background()
    code = getattr(S, "CODE", "")
    check(f"{name}: inline code, bullets and numbers share a colour that is not the accent",
          code and code != S.ACCENT and f"{code}stats.py" in answer("see `stats.py`")
          and f"{code}•" in answer("- one") and f"{code}1." in answer("1. one")
          and S.ACCENT not in answer("- `a`"), repr(answer("- `a`")))
    check(f"{name}: and it reads there", code and contrast(colour(code, False), ground) >= 4.5)
    # Not MUTED: it draws rails and asides, and the check below keeps it to them.
    said = {value: round(contrast(colour(getattr(S, value), False), ground), 2)
            for value in ("GRAY", "OK", "WARN", "ERR", "INFO", "PURPLE", "USER_CLR")}
    check(f"{name}: and so do the hints, and what says how it went",
          min(said.values()) >= 4.5, str(said))
    styles = picker._styles()
    check(f"{name}: a picker has the same colours",
          all(styles[style] == "fg:#%02x%02x%02x" % colour(getattr(S, value), False)
              for style, value in (("accent", "ACCENT"), ("info", "INFO"), ("muted", "MUTED"),
                                   ("gray", "GRAY"), ("tab", "GRAY"), ("ok", "OK"),
                                   ("err", "ERR"))), str(styles))
    check(f"{name}: and so has a line that starts with !",
          app._shell_style() == "fg:#%02x%02x%02x" % colour(S.WARN, False))
    for value in names:
        setattr(S, value, saved[value])
check("a table's code is in it too",
      f"{getattr(S, 'CODE', '-')}x" in "\n".join(
          renderer._format_table(["| a | b |", "|---|---|", "| `x` | y |"])))
check("a heading keeps the accent", S.ACCENT in answer("## What changed"))

# ---------------------------------------------------------------------------
print("\n--- nothing a person must act on is drawn in the dimmest colour ---")
import ast                          # noqa: E402
import glob                         # noqa: E402

# A command, a key, or what an answer will do.
ACT = re.compile(r"(?<![\w.<>*])/[a-z][a-z-]+\b(?!/)|\bCtrl\+|\b[Ss]hift\+|\bEnter\b|\bEsc\b"
                 r"|blank (?:to|skips)|always allow|choose which|Usage:|saved to \.perm")
# These say what happened; there is nothing in them to do.
SAID = ("/rewind: nothing", "/plugin - closed", "◆ /init - ", "↳ /btw ", "◆ /tdd lifted",
        "◆ /deepthink is for", "(/add-dir)")


def drawn_runs(node):
    """An f-string as (colour name, text) runs."""
    runs = [["", ""]]
    for part in node.values:
        value = getattr(part, "value", None)
        if isinstance(part, ast.Constant):
            runs[-1][1] += str(value)
        elif (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name)
              and value.value.id == "S"):
            runs.append([value.attr, ""])
        else:
            runs[-1][1] += "{}"
    return runs


dim = []
for path in sorted(glob.glob(os.path.join(os.path.dirname(tui.__file__), "*.py"))):
    with open(path, encoding="utf-8") as file:
        tree = ast.parse(file.read())
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        runs = drawn_runs(node)
        for index, (name, text) in enumerate(runs):
            # The words around a command in another colour are its sentence.
            beside = any(ACT.match(other) and shade in ("GRAY", "ACCENT")
                         for shade, other in runs[max(0, index - 1):index + 2])
            if (name == "MUTED" and not text.strip().startswith(SAID)
                    and (ACT.search(text) or beside and re.search(r"[a-z]{2}", text))):
                dim.append(f"{os.path.basename(path)}:{node.lineno}")
check("no command, key or consequence is in MUTED", not dim, f"{len(dim)}: {dim[:90]}")

shown = picker.Picker([{"header": "H", "question": "Q?", "options": [
    {"label": "one", "description": "what one does"}, {"label": "two"}]}])
drawn = [part[:2] for part in picker.render(shown, 80, 24)]
check("nor a picker's keys, nor what an option does",
      [style for style, text in drawn if "what one does" in text or "Enter choose" in text]
      == ["class:gray", "class:gray"], str(drawn))

# ---------------------------------------------------------------------------
print("\n--- the phone draws the terminal's colours ---")
import json                         # noqa: E402
import shutil                       # noqa: E402
import subprocess                   # noqa: E402
from aetheris import remote, toolspin   # noqa: E402


def css(code):
    return "#%02x%02x%02x" % colour(code, False)


for name, value in (("accent", S.ACCENT), ("ok", S.OK), ("warn", S.WARN), ("err", S.ERR),
                    ("muted", S.GRAY)):
    check(f"--{name} is the terminal's", f"--{name}:{css(value)};" in remote.PAGE)
check("nothing is left to fill in but the token",
      set(re.findall(r"__[A-Z]+__", remote.PAGE)) == {"__TOKEN__"},
      str(set(re.findall(r"__[A-Z]+__", remote.PAGE))))
frames = re.search(r"const FRAMES = (\[.*?\]);", remote.PAGE)
check("its star is the terminal's", frames is not None and json.loads(frames.group(1))
      == list(getattr(toolspin, "THINKING", ())))

config.use_light_background()
try:
    sent = remote._clean("".join(getattr(S, name) + name for name in names))
finally:
    for name in names:
        setattr(S, name, saved[name])
check("the page is always dark, so a light terminal's transcript goes in the dark colours",
      sent == "".join(saved[name] + name for name in names), repr(sent)[:300])

cyan = json.loads(re.search(r"const BASIC = (\[.*?\]);", remote.PAGE, re.DOTALL).group(1))[6]
check("a command's cyan is still cyan there",
      int(cyan[1:3], 16) < min(int(cyan[3:5], 16), int(cyan[5:7], 16)), cyan)

node = shutil.which("node")
if node is None:
    print("  [skip] no node to run the page's script with")
else:
    script = remote.PAGE[remote.PAGE.index("const BASIC"):remote.PAGE.index("function add(")]
    row = "".join(tools._diff_row(2, "+", f"a {S.ADD_WORD}b{S.ADD_BG}", 1, S.ADD_BG, 12))
    script += """
    const spans = [];
    global.document = { createElement: () => ({ style: {} }) };
    paint({ appendChild: s => spans.push(s) }, process.argv[1]);
    paint({ appendChild: s => spans.push(s) }, "\\x1b[48;5;20mx\\x1b[38;5;34my\\x1b[41;32mz");
    console.log(JSON.stringify(spans.map(
        s => [s.textContent, s.style.color || "", s.style.background || "", s.style.fontWeight || ""])));
    """
    ran = subprocess.run([node, "-e", script, row], capture_output=True, text=True,
                         encoding="utf-8", timeout=60)
    spans = {part[0].strip(): part[1:] for part in json.loads(ran.stdout or "[]")}

    def painted(code):
        return ["rgb(%d,%d,%d)" % colour(code, False), "rgb(%d,%d,%d)" % colour(code, True)]

    check("an added row has its background there, and its words theirs",
          spans.get("a") == painted(S.ADD_BG) + [""]
          and spans.get("b") == painted(S.ADD_WORD) + ["600"], str(spans) + ran.stderr[-300:])
    check("a colour of 256 is not read as three others",
          spans.get("x") == ["", "", ""] and spans.get("y") == ["", "", ""]
          and spans.get("z") == [css(S.OK), "", ""], str(spans))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("looks checks passed")
