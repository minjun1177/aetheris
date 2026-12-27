"""The typing box that stays at the bottom while a turn runs (`typebox`).

Run as a person has it: the real `aetheris` in a pseudo-terminal, against a
scripted Ollama that answers slowly. What is checked: the box is there during
the reply and what is typed shows in it; a line sent meanwhile goes out by
itself as the next message, with the half-typed one after it kept; Esc stops a
reply and a running tool, asks what to do instead and never counts towards
quitting; a question has the terminal and its echo to itself; and leaving gives
the terminal back as it was. Windows has no pseudo-terminal here: only what
needs none is checked there.
"""
import codecs
import io
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
HOME = tempfile.mkdtemp(prefix="typebox-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config, tui, typebox          # noqa: E402
from fakes.fake_ollama import FakeOllama, tool      # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra and not ok else ''}")


def plain(text):
    return re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[78D]", "", text)


print("--- what the box says ---")
real_tw, config.tw = config.tw, lambda: 30
typebox.bottom = lambda: "  manual"
tui.typed_ahead = "hello\tyou"
rows = [plain(row) for row in typebox._rows()]
check("a rule, the line with its cursor, a rule, the mode",
      rows == ["─" * 30, "  ❯ hello you", "─" * 30, "  manual"], str(rows))
tui.typed_ahead = "가" * 40 + "끝"
line = plain(typebox._rows()[1])
check("a line too long for it shows its end, and stays on one row",
      line.startswith("  ❯ …") and line.endswith("끝")
      and sum(map(config.cell_width, line)) <= 30, repr(line))
tui.typed_ahead, config.tw = "", real_tw
real_stdin, sys.stdin = sys.stdin, io.StringIO()       # also when a developer runs this at a terminal
typebox.open_box()
check("no terminal, no box", not typebox.active() and not typebox.shown())
with typebox.aside():
    check("and nothing to put aside", not typebox.shown())
sys.stdin = real_stdin


def typed(*reads):
    """What is queued and what is left in the box after `reads` of the keyboard."""
    tui.typed_ahead, tui.steered[:] = "", []
    said, real = io.StringIO(), sys.stdout
    sys.stdout = said
    try:
        for keys in reads:
            tui._typed(keys, lambda: None)
    finally:
        sys.stdout = real
    left, tui.typed_ahead = tui.typed_ahead, ""
    return list(tui.steered), left


print("\n--- a paste is text, whatever is in it ---")
LOG = "here is the log:\r!touch PWNED\r/clear\rafter"
for label, reads in (("marked by the terminal", (f"\x1b[200~{LOG}\x1b[201~",)),
                     ("marked, in two reads", (f"\x1b[200~{LOG[:20]}", f"{LOG[20:]}\x1b[201~")),
                     ("not marked, but all at once", (LOG + "\r",)),
                     ("not marked, in two reads", (LOG[:29] + "\r", "!more\r"))):
    queued, left = typed(*reads)
    check(f"{label}: no line of it is sent or run", queued == [] and left != "", str((queued, left)))
queued, left = typed(f"\x1b[200~{LOG}\x1b[201~")
time.sleep(0.3)
queued, left = typed(f"see: \x1b[200~{LOG}\x1b[201~", "\r")
check("Enter sends it as one message, whole", queued == ["see: " + LOG.replace("\r", "\n")] and left == "", str(queued))
time.sleep(0.3)
check("a short paste is typed text", typed("\x1b[200~one word\x1b[201~")[1] == "one word")
check("Backspace takes a pasted block whole", typed(f"a \x1b[200~{LOG}\x1b[201~", "\x7f")[1] == "a ")
time.sleep(0.3)
check("a line and its Enter in one read is still sent", typed("carry on\r") == (["carry on"], ""))

time.sleep(0.3)
check("a Korean input method may send Enter before the syllable it was still composing",
      typed("\uc548\r\ub155") == (["\uc548\ub155"], ""), str(typed("\uc548\r\ub155")))

print("\n--- Esc ends a wait ---")
real_stop, tui.can_stop = tui.can_stop, lambda: True


class Stopped(Exception):
    pass


def stopped(*_):
    raise Stopped


before = signal.signal(signal.SIGINT, stopped)
tui.escaped = False
threading.Timer(0.3, typebox._stop_turn).start()
began = time.monotonic()
try:
    time.sleep(8)
except Stopped:
    pass
took = time.monotonic() - began
signal.signal(signal.SIGINT, before)
tui.can_stop, tui.escaped = real_stop, False
check("a sleep on the main thread", took < 4, f"{took:.1f}s")

import asyncio                                      # noqa: E402
from aetheris import app                            # noqa: E402


async def pressed_esc():
    give_back = app._own_ctrl_c()
    app._stoppable, app._last_interrupt, tui.escaped = True, -100.0, False
    threading.Timer(0.3, typebox._stop_turn).start()
    began, leaving = time.monotonic(), None
    try:
        await asyncio.sleep(8)
    except (KeyboardInterrupt, asyncio.CancelledError) as caught:
        leaving = app._interrupted(caught)
        await app._absorb_cancel()
    app._stoppable = False
    give_back()
    return leaving, app._last_interrupt, tui.escaped, time.monotonic() - began < 4

check("a turn waiting for its answer, and it is no Ctrl+C towards quitting",
      asyncio.run(pressed_esc()) == (False, -100.0, True, True))
tui.escaped = False

print("\n--- an arrow key that arrives in two reads ---")
real = typebox._keys, typebox._press, typebox.refresh


def acted_on(*reads):
    coming, acted = list(reads), []

    def keys(decoder, wait):
        if not coming:
            typebox._open = False
            return ""
        return coming.pop(0)
    typebox._keys, typebox._press, typebox.refresh = keys, acted.append, lambda: None
    typebox._open = True
    typebox._read()
    typebox._keys, typebox._press, typebox.refresh = real
    return acted


check("is one key, and not Esc", acted_on("ab\x1b", "[A", "") == ["ab", "\x1b[A"], str(acted_on("ab\x1b", "[A", "")))
check("Esc alone is Esc, once nothing follows it", acted_on("\x1b", "", "") == ["\x1b"])

print("\n--- the Windows console ---")
import types                                        # noqa: E402
fake_console = types.ModuleType("msvcrt")
waiting = list("a\ud83d\ude00\ud55c\ud83d")
fake_console.kbhit, fake_console.getwch = lambda: bool(waiting), lambda: waiting.pop(0)
real_console, sys.modules["msvcrt"] = sys.modules.get("msvcrt"), fake_console
first = tui.console_keys()
waiting += "\ude80"
second = tui.console_keys()
if real_console is None:
    del sys.modules["msvcrt"]
else:
    sys.modules["msvcrt"] = real_console
check("an emoji is one character, also when a look ends in the middle of it",
      (first, second) == ("a\U0001f600\ud55c", "\U0001f680"), ascii((first, second)))

if os.name != "nt" and hasattr(os, "openpty"):
    import fcntl
    import struct
    import subprocess
    import termios

    LINES, COLUMNS = 24, 80
    WORK = tempfile.mkdtemp(prefix="typebox-work-")
    HOUSE = tempfile.mkdtemp(prefix="typebox-house-")
    os.makedirs(os.path.join(HOUSE, ".aetheris"))
    with open(os.path.join(HOUSE, ".aetheris", "settings.json"), "w", encoding="utf-8") as handle:
        json.dump({"AUTO_TITLE": False, "CHANNEL_ENABLED": False, "UPDATE_CHECK": False}, handle)

    class Session:
        """`aetheris` in a terminal of its own, its screen as the bytes it wrote."""

        def __init__(self, url):
            self.master, slave = os.openpty()
            self.slave = slave
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", LINES, COLUMNS, 0, 0))
            self.before = termios.tcgetattr(slave)
            environment = {k: v for k, v in os.environ.items() if not k.startswith("AETHERIS_")}
            environment.update(HOME=HOUSE, OLLAMA_HOST=url, TERM="xterm-256color", PYTHONPATH=ROOT,
                               AETHERIS_KEYRING="off", AETHERIS_ACCEPT_TERMS="1", PYTHONIOENCODING="utf-8")
            self.text, self.process = "", subprocess.Popen(
                [sys.executable, "-m", "aetheris"], stdin=slave, stdout=slave, stderr=slave,
                cwd=WORK, env=environment, start_new_session=True)
            threading.Thread(target=self.read, daemon=True).start()

        def read(self):
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while True:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    return
                if not data:
                    return
                self.text += decoder.decode(data)
                for _ in range(data.count(b"\x1b[6n")):
                    os.write(self.master, b"\x1b[1;1R")

        def until(self, wanted, seconds=20, since=0):
            """Wait for `wanted` to be written after `since`; where it ends, or -1."""
            give_up = time.monotonic() + seconds
            while time.monotonic() < give_up:
                at = self.text.find(wanted, since)
                if at >= 0:
                    return at + len(wanted)
                time.sleep(0.02)
            return -1

        def type(self, text):
            os.write(self.master, text.encode())

        def echoes(self):
            return bool(termios.tcgetattr(self.slave)[3] & termios.ECHO)

        def close(self):
            self.process.kill()
            self.process.wait()

    MARGIN, NO_MARGIN = f"\x1b[1;{LINES - 4}r", "\x1b[r"
    ASKED = "⎿ Interrupted · What should Aetheris do instead?"
    SECONDS = 1000 + os.getpid()          # this run's own, for `pgrep` to tell it by
    SLEEP = f"{sys.executable} -c 'import time; time.sleep({SECONDS})'"
    long = "\n".join(f"row {n} of the answer" for n in range(1, 41))
    OTHER = os.path.join(WORK, "ran_second")
    thought = "<think>" + "\n".join(f"idea {n} here" for n in range(1, 31)) + "</think>Thought over."
    script = [("BOTH", [f'{tool("run_cmd", command=SLEEP).as_text()}\n'
                        f'{tool("run_cmd", command=f"touch {OTHER}").as_text()}', "never said"]),
              ("SAGA", ["\n".join(f"part {n} of the saga" for n in range(1, 61))]),
              ("PONDER", [thought]), ("LONG", [long]), ("TOOL", [tool("run_cmd", command=SLEEP), "never said"]),
              ("next one", ["Read it."]), ("half kept", ["Whole."]), ("other way", ["Turned."])]
    with FakeOllama(script, delay=0.02) as fake:
        run = Session(fake.url)
        try:
            print("\n--- typing while it answers ---")
            check("the prompt opens", run.until("❯") > 0, run.text[-300:])
            time.sleep(1)
            at = len(run.text)
            run.type("LONG\r")
            check("the last rows are kept out of what scrolls", run.until(MARGIN, since=at) > 0, repr(run.text[at:][-300:]))
            check("the answer starts", run.until("row 2 of", since=at) > 0)
            run.type("next one")
            shown = run.until(f"\x1b[{LINES - 2};13H\x1b[?25h", 5, run.until("❯\x1b[0m next one", 5, at))
            check("what is typed shows in the box, during the answer, with the cursor behind it",
                  shown > 0 and "row 40 of" not in run.text[at:shown], repr(run.text[-200:]))
            run.type("\r")
            check("Enter queues it", run.until("queued:", 5, at) > 0)
            run.type("half ")
            check("and the box is there for another", run.until("❯\x1b[0m half ", 5, at) > 0)
            answered = run.until("Read it.", since=at)
            check("the queued line is sent by itself, though another is half-typed", answered > 0,
                  run.text[-300:])
            typed = [[m["content"] for m in chat["messages"] if m["role"] == "user"][-1] for chat in fake.chats]
            check("alone", typed == ["LONG", "next one"], str(typed))
            check("the rows are given back for the prompt",
                  run.until(NO_MARGIN, since=answered) > 0 and run.until("[?25h", since=answered) > 0)
            time.sleep(0.8)
            run.type("kept\r")
            check("and what was half-typed is in it", run.until("Whole.", since=answered) > 0, run.text[-300:])
            time.sleep(0.8)

            print("\n--- Esc ---")
            at = len(run.text)
            run.type("LONG\r")
            run.until("row 2 of", since=at)
            run.type("\x1b")
            asked = run.until(ASKED, 5, at)
            check("stops the reply and asks what instead", asked > 0 and "row 40 of" not in run.text[at:],
                  repr(run.text[-300:]))
            time.sleep(0.5)
            check("without a word on quitting", "Ctrl+C again" not in run.text[at:])

            at = len(run.text)
            run.type("TOOL\r")
            check("a question comes", run.until("Allow?", since=at) > 0, run.text[-300:])
            check("with the rows given back and the terminal's own echo",
                  run.text.rfind(NO_MARGIN) > run.text.rfind(MARGIN) and run.echoes())
            run.type("y\r")
            check("answered, the box is back while the tool runs",
                  run.until(MARGIN, 5, run.text.rfind("Allow?")) > 0 and run.until("Running", 5, at) > 0)
            check("and keys are not echoed over it", not run.echoes())
            check("nor kept by the terminal, as macOS keeps Ctrl+O",
                  not termios.tcgetattr(run.slave)[3] & termios.IEXTEN)
            run.type("hurry\r")
            at_queued = run.until("queued:", 5, at)
            check("the spinner goes on after a line is queued", at_queued > 0 and run.until("Running", 3, at_queued) > 0)
            run.type("\x1b")
            run.type("[A")
            time.sleep(0.4)
            check("an arrow key is not Esc", ASKED not in run.text[at:])
            run.type("\x1b")
            check("Esc stops the tool", run.until(ASKED, 8, at) > 0, repr(run.text[-400:]))
            left = subprocess.run(["pgrep", "-f", f"time.sleep\\({SECONDS}\\)"], capture_output=True, text=True).stdout.split()
            mine = [p for p in left if p != str(os.getpid())]
            check("and what it started is gone", not mine, str(mine))
            run.type("\x03")
            time.sleep(1.5)
            check("an Esc and a Ctrl+C in one second do not quit",
                  run.process.poll() is None and "Goodbye!" not in run.text[at:])
            run.type("\x1b")
            time.sleep(0.8)

            at = len(run.text)
            run.type("BOTH\r")
            run.until("Allow?", since=at)
            run.type("y\r")
            run.until("Running", 5, run.text.rfind("Allow?"))
            time.sleep(0.3)
            run.type("\x1b")
            check("Esc stops the calls after the one it stopped, too", run.until(ASKED, 8, at) > 0
                  and run.text.count("Allow?", at) == 1 and not os.path.exists(OTHER), repr(run.text[at:][-300:]))
            time.sleep(0.8)

            at = len(run.text)
            run.type("/btw LONG\r")
            run.until("row 2 of", 8, at)
            run.type("\x1b")
            time.sleep(1)
            check("Esc in /btw says nothing on quitting", "Ctrl+C again" not in run.text[at:], repr(run.text[at:][-300:]))
            run.type("\x1b")
            time.sleep(0.5)

            print("\n--- other keys, and the terminal's size, during a turn ---")
            at = len(run.text)
            run.type("PONDER\r")
            run.until(MARGIN, since=at)
            time.sleep(0.5)
            run.type("\x0f")
            check("Ctrl+O opens the thinking", run.until("idea 2 here", 5, at) > 0, repr(run.text[-300:]))
            run.type("\x1b[Z")
            check("Shift+Tab says the new mode under the line", run.until("plan mode on", 5, at) > 0)
            susp = termios.tcgetattr(run.slave)[6][termios.VSUSP]
            check("Ctrl+Z does not stop the program with the box up", susp != run.before[6][termios.VSUSP], str(susp))
            fcntl.ioctl(run.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, COLUMNS, 0, 0))
            check("another size, another place for the box", run.until("\x1b[1;26r", 5, at) > 0)
            fcntl.ioctl(run.slave, termios.TIOCSWINSZ, struct.pack("HHHH", LINES, COLUMNS, 0, 0))
            check("and back", run.until(MARGIN, 5, run.text.rfind("\x1b[1;26r")) > 0)
            run.until("Thought over.", since=at)
            time.sleep(1.5)
            at = len(run.text)
            run.type("other way\r")
            check("and the next message goes on from there", run.until("Turned.", since=at) > 0, run.text[-300:])
            time.sleep(0.8)

            print("\n--- the wheel, during the answer ---")
            at = len(run.text)
            run.type("SAGA\r")
            run.until("part 25 of", since=at)
            run.type("\x1b[<64;5;5M")
            up = run.until("scrolled back", 5, at)
            check("scrolls what is above the box, and says so", up > 0, repr(run.text[-300:]))
            time.sleep(0.6)
            check("the answer waits meanwhile: nothing moves under the eyes",
                  "\n" not in run.text[up:], repr(run.text[up:][-300:]))
            run.type("x")
            check("a key goes back to it, and is typed", run.until("❯\x1b[0m x", 5, up) > 0, repr(run.text[-300:]))
            back = run.until("part 60 of", 60, up)        # a macOS runner takes four times as long
            lost = [n for n in range(1, 61) if f"part {n} of" not in run.text[at:]]
            check("every line that came meanwhile is written", back > 0 and not lost, str(lost))
            run.until("\x1b[?1002l", 20, back)
            time.sleep(1.5)
            run.type("\x7f")
            check("the mouse is the prompt's again, or the shell's",
                  run.text.rfind("\x1b[?1002l") > run.text.rfind("\x1b[?1002h"))

            print("\n--- a turn begun on a low terminal ---")
            fcntl.ioctl(run.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 10, COLUMNS, 0, 0))
            time.sleep(1)
            at = len(run.text)
            run.type("LONG\r")
            run.until("row 2 of", since=at)
            check("has no box", "\x1b[1;" not in "".join(re.findall(r"\x1b\[1;\d+r", run.text[at:])))
            fcntl.ioctl(run.slave, termios.TIOCSWINSZ, struct.pack("HHHH", LINES, COLUMNS, 0, 0))
            grown = run.until(MARGIN, 5, at)
            check("and gets it when the terminal grows", grown > 0 and "row 40 of" not in run.text[at:grown])
            run.until("row 40 of", since=at)
            time.sleep(1.5)

            print("\n--- a command sent meanwhile, and leaving ---")
            at = len(run.text)
            run.type("LONG\r")
            run.until("row 2 of", since=at)
            run.type("/exit\r")
            check("it says it waits for the turn to end", run.until("it runs once this turn is over", 5, at) > 0)
            check("then it runs", run.until("aetheris --resume ", since=at) > 0, run.text[-300:])
            run.process.wait(10)
            check("after the whole answer", 0 < run.text.find("row 40 of", at) < run.text.find("Goodbye!", at))
            check("the terminal is as it was", termios.tcgetattr(run.slave)[3] & ~getattr(termios, "PENDIN", 0)
                  == run.before[3] & ~getattr(termios, "PENDIN", 0))
            check("nothing kept out of what scrolls, and the cursor shown",
                  run.text.rfind(NO_MARGIN) > run.text.rfind(MARGIN)
                  and run.text.rfind("\x1b[?25h") > run.text.rfind("\x1b[?25l"))
        finally:
            run.close()
    shutil.rmtree(WORK, ignore_errors=True)
    shutil.rmtree(HOUSE, ignore_errors=True)
if os.name == "nt":
    print("\n--- a real console ---")
    import subprocess
    told = os.path.join(HOME, "console.json")
    child = os.path.join(HOME, "console.py")
    with open(child, "w", encoding="utf-8") as handle:
        handle.write(f"import sys; sys.path[:0] = [{ROOT!r}]\n" + '''
import ctypes, json, time
from prompt_toolkit.win32_types import INPUT_RECORD
from aetheris import typebox
said = {}
try:
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    console = ctypes.c_void_p(kernel32.GetStdHandle(-10))
    def press(text):
        records = (INPUT_RECORD * (2 * len(text)))()
        for index, char in enumerate(text):
            for up in (0, 1):
                record = records[2 * index + up]
                record.EventType = 1
                record.Event.KeyEvent.KeyDown = 1 - up
                record.Event.KeyEvent.RepeatCount = 1
                record.Event.KeyEvent.uChar.UnicodeChar = char
        wrote = ctypes.c_ulong()
        kernel32.WriteConsoleInputW(console, records, len(records), ctypes.byref(wrote))
        return wrote.value
    before = ctypes.c_ulong()
    kernel32.GetConsoleMode(console, ctypes.byref(before))
    give_back = typebox._take_keyboard()
    during = ctypes.c_ulong()
    kernel32.GetConsoleMode(console, ctypes.byref(during))
    said["wrote"] = press("\\uac00\\ub098 \\ud55c\\ud83d\\ude00")
    said["read"] = typebox._console_text()
    press("\\uac00\\r")
    said["enter"] = typebox._console_text()
    said["empty"] = typebox._console_text()
    give_back()
    after = ctypes.c_ulong()
    kernel32.GetConsoleMode(console, ctypes.byref(after))
    said["modes"] = [before.value, during.value, after.value]
except Exception as error:
    said["error"] = repr(error)
json.dump(said, open(sys.argv[1], "w"))
''')
    subprocess.run([sys.executable, child, told], creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=60)
    with open(told, encoding="utf-8") as handle:
        said = json.load(handle)
    print("  ", ascii(said))
    check("Hangul and an emoji are read as they were typed",
          said.get("read") == "\uac00\ub098 \ud55c\U0001f600", ascii(said))
    check("and Enter behind a syllable", said.get("enter") == "\uac00\r" and said.get("empty") == "")
    before, during, after = said.get("modes") or (0, 0, 1)
    check("no echo and no line editing meanwhile, Ctrl+C still a signal, and all put back",
          before == after and not during & 0x6 and during & 0x1, str(said.get("modes")))
shutil.rmtree(HOME, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("typing box checks passed")
