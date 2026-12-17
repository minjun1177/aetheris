"""Ctrl+B while a long tool call waits: it moves to the background.

The keys are read by a thread of their own (`tui.watch_move_key`), because a
tool runs on the main thread and the event loop that reads keys during a reply
is blocked meanwhile. What is checked, through a real pseudo-terminal: Ctrl+B
is acted on once; other keys wait for the next prompt; a question being asked
(`tui._ASKING`) keeps its keys; the terminal is put back as it was; and with no
room for another job, the key says so once and moves nothing. The Windows
console is stood in for by a fake `msvcrt`.
"""
import io
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="movekey-home-")

from aetheris import background, config, tui   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def until(condition, seconds=2.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


print("--- no terminal, nothing watched ---")
check("stdin that is not a terminal starts nothing",
      callable(tui.watch_move_key(lambda: None)))

if os.name != "nt" and hasattr(os, "openpty"):
    import termios
    print("\n--- through a pseudo-terminal ---")
    master, slave = os.openpty()
    real_stdin, sys.stdin = sys.stdin, os.fdopen(slave, "r")
    before = termios.tcgetattr(slave)
    pressed = []
    stop = tui.watch_move_key(lambda: pressed.append(1))
    try:
        os.write(master, b"\x02")
        check("Ctrl+B is acted on, once", until(lambda: pressed == [1]), str(pressed))
        quiet = termios.tcgetattr(slave)
        check("while it watches, keys are not echoed and Ctrl+C still interrupts",
              not quiet[3] & termios.ECHO and quiet[3] & termios.ISIG)
        out, real_out = io.StringIO(), sys.stdout
        sys.stdout = out
        try:
            os.write(master, b"next question\r")
            check("other keys wait for the next prompt",
                  until(lambda: tui.steered == ["next question"]), str(tui.steered))
        finally:
            sys.stdout = real_out
        tui.take_steered()
        worst = 0.0
        for _ in range(10):
            started = time.time()
            with tui._ASKING:
                worst = max(worst, time.time() - started)
            time.sleep(0.03)
        check("a question takes the keys at once, not after the watcher's next wait",
              worst < 0.05, f"{worst:.2f}s")
        asking, release = threading.Event(), threading.Event()

        def ask():
            with tui._ASKING:
                asking.set()
                release.wait(5)
        threading.Thread(target=ask, daemon=True).start()
        asking.wait(5)
        time.sleep(0.2)          # the watcher is past any read it began
        os.write(master, b"\x02")
        time.sleep(0.4)
        check("a question on screen keeps its keys", pressed == [1], str(pressed))
        release.set()
        check("and the key is read once it is answered", until(lambda: pressed == [1, 1]),
              str(pressed))
    finally:
        stop()
    after = termios.tcgetattr(slave)
    # BSD kernels (macOS) set PENDIN themselves on the way back to canonical mode
    after[3] &= ~getattr(termios, "PENDIN", 0)
    before[3] &= ~getattr(termios, "PENDIN", 0)
    check("stopped, the terminal is as it was", after == before,
      "" if after == before else f"{after} != {before}")
    os.write(master, b"\x02")
    time.sleep(0.3)
    check("and nothing is read any more", pressed == [1, 1])
    sys.stdin = real_stdin

print("\n--- the Windows console ---")
fake = types.ModuleType("msvcrt")
queued = list("\x02x")
fake.kbhit = lambda: bool(queued)
fake.getwch = lambda: queued.pop(0)
sys.modules["msvcrt"] = fake


class Tty(io.StringIO):
    def isatty(self):
        return True


real_os, real_stdin = config.CURRENT_OS, sys.stdin
config.CURRENT_OS, sys.stdin = "Windows", Tty()
pressed = []
stop = tui.watch_move_key(lambda: pressed.append(1))
try:
    check("Ctrl+B from the console is acted on", until(lambda: pressed == [1]), str(pressed))
    check("and the other key is kept", until(lambda: tui.typed_ahead.endswith("x")))
finally:
    stop()
    config.CURRENT_OS, sys.stdin = real_os, real_stdin
    del sys.modules["msvcrt"]
    tui.typed_ahead = ""

print("\n--- waiting(): the key, with and without room ---")
held = []
real_watch, real_room = tui.watch_move_key, background.room
tui.watch_move_key = lambda on_ctrl_b: (held.append(on_ctrl_b), lambda: held.append("stopped"))[1]
try:
    background.MOVE.set()
    with background.waiting():
        check("a call starts with no key pressed", not background.MOVE.is_set())
        held[0]()
        check("Ctrl+B with room asks for the move", background.MOVE.is_set())
        background.MOVE.clear()
        background.room = lambda: False
        out, real_out = io.StringIO(), sys.stdout
        sys.stdout = out
        try:
            held[0]()
            held[0]()
        finally:
            sys.stdout = real_out
        check("with no room it says so once and moves nothing",
              not background.MOVE.is_set() and out.getvalue().count("this one stays") == 1,
              out.getvalue())
    check("the watcher stops with the wait", held[-1] == "stopped")
finally:
    tui.watch_move_key, background.room = real_watch, real_room

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("move key checks passed")
