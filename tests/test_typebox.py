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
import json
import os
import re
import shutil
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
      rows == ["─" * 30, "  ❯ hello you ", "─" * 30, "  manual"], str(rows))
tui.typed_ahead = "가" * 40 + "끝"
line = plain(typebox._rows()[1])
check("a line too long for it shows its end, and stays on one row",
      line.startswith("  ❯ …") and line.endswith("끝 ")
      and sum(map(config.cell_width, line)) <= 30, repr(line))
tui.typed_ahead, config.tw = "", real_tw
typebox.open_box()
check("no terminal, no box", not typebox.active() and not typebox.shown())
with typebox.aside():
    check("and nothing to put aside", not typebox.shown())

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
            while True:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    return
                if not data:
                    return
                self.text += data.decode("utf-8", "replace")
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
    script = [("LONG", [long]), ("TOOL", [tool("run_cmd", command=SLEEP), "never said"]),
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
            shown = run.until("next one\x1b[7m \x1b[0m", 5, at)
            check("what is typed shows in the box, during the answer",
                  shown > 0 and "row 40 of" not in run.text[at:shown], repr(run.text[-200:]))
            run.type("\r")
            check("Enter queues it", run.until("queued:", 5, at) > 0)
            run.type("half ")
            check("and the box is there for another", run.until("half \x1b[7m", 5, at) > 0)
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
            time.sleep(0.5)
            run.type("\x1b[A")
            time.sleep(0.4)
            check("an arrow key is not Esc", ASKED not in run.text[at:])
            run.type("\x1b")
            check("Esc stops the tool", run.until(ASKED, 8, at) > 0, repr(run.text[-400:]))
            left = subprocess.run(["pgrep", "-f", f"time.sleep\\({SECONDS}\\)"], capture_output=True, text=True).stdout.split()
            mine = [p for p in left if p != str(os.getpid())]
            check("and what it started is gone", not mine, str(mine))
            time.sleep(0.5)
            run.type("\x1b")
            time.sleep(0.8)
            check("two in a second do not quit", run.process.poll() is None)
            at = len(run.text)
            run.type("other way\r")
            check("and the next message goes on from there", run.until("Turned.", since=at) > 0, run.text[-300:])
            time.sleep(0.8)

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
shutil.rmtree(HOME, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("typing box checks passed")
