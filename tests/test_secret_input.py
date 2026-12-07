"""Questions at the keyboard: an API key shows as `****`, and a question with
fixed answers is asked again until it gets one.

A key read with plain `input()` stayed on the screen and in the scrollback,
and since stdout is wrapped there was no line editing: the arrow keys put
`^[[D` into the key. `tui._collect_secret` reads key by key instead, so the
key reading is checked here with the byte streams a terminal and Windows'
`getwch` send, and once for real through a pseudo-terminal where there is one.
"""
import atexit
import builtins
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="secret_input-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="secret-home-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config  # noqa: E402
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False

from aetheris import tui  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def collect(keys, windows=False):
    stream = iter(keys)
    out = io.StringIO()
    typed = tui._collect_secret(lambda: next(stream, ""), out, windows=windows)
    return typed, out.getvalue()


print("--- a key, key by key ---")
typed, shown = collect("sk-1\x1b[D\x1b[C23\r")
check("arrow keys are not part of it", typed == "sk-123", repr(typed))
check("and only stars are shown", shown == "******\n", repr(shown))
typed, _ = collect("ab\x1bOAc\x1b[3~\x1b[200~d\x1b[201~\n")
check("nor SS3 arrows, Delete or paste markers", typed == "abcd", repr(typed))
typed, shown = collect("abc\x7f\x08d\r")
check("backspace takes one back", typed == "ad" and shown == "***\b \b\b \b*\n", repr(shown))
typed, _ = collect("\x1bxy\r")
check("Esc on its own drops nothing after it", typed == "xy", repr(typed))
typed, _ = collect("k\te\x01y\r")
check("other control keys are ignored", typed == "key", repr(typed))
typed, _ = collect("k\xe0Ke\x00;y\r", windows=True)
check("Windows: an arrow's 0xE0 prefix and scan code are dropped", typed == "key", repr(typed))
typed, _ = collect("\xe0K\r")
check("but 0xE0 is an ordinary character off Windows", typed == "\xe0K", repr(typed))
try:
    collect("ab\x03")
    check("Ctrl+C interrupts", False)
except KeyboardInterrupt:
    check("Ctrl+C interrupts", True)
try:
    collect("")
    check("end of input on an empty line is no answer", False)
except EOFError:
    check("end of input on an empty line is no answer", True)
for keys in ("ab", "ab\x04"):
    try:
        collect(keys)
        check(f"end of input mid-key is no answer either: {keys!r}", False)
    except EOFError:
        check(f"end of input mid-key is no answer either: {keys!r}", True)

print("\n--- a question with fixed answers is asked again ---")
said = iter(["", "x", "yes", "A"])
asked = []


def typed_in(prompt=""):
    asked.append(prompt)
    return next(said)


real, builtins.input = builtins.input, typed_in
try:
    answer = tui.ask_the_driver("t", (), [("y", "Allow"), ("n", "Deny"), ("a", "Always")], "> ")
finally:
    builtins.input = real
check("until it is one of them, in any case", answer == "A" and len(asked) == 4, (answer, asked))
said = iter(["anything at all"])
builtins.input = lambda prompt="": next(said)
try:
    answer = tui.ask_the_driver("t", (), [("y", "Allow")], "> ", free_text=True)
finally:
    builtins.input = real
check("but free text is taken as typed", answer == "anything at all")
builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError)
try:
    answer = tui.ask_the_driver("t", (), [("y", "Allow"), ("n", "Deny")], "> ")
finally:
    builtins.input = real
check("and end of input is still no answer", answer is None)
from aetheris import connect  # noqa: E402
said = iter(["13", "x", "2"])
asked = []
real_ask = tui.ask_the_driver
tui.ask_the_driver = lambda *args, **kwargs: typed_in()
try:
    with contextlib.redirect_stdout(io.StringIO()):
        picked = connect._choose("Connect to", ["a", "b", "c"], str)
finally:
    tui.ask_the_driver = real_ask
check("/connect's numbered list asks again on a number off the list", picked == 1 and len(asked) == 3,
      (picked, asked))

if os.name != "nt":
    print("\n--- through a real terminal ---")
    import pty
    import select
    child = ("import sys; sys.path.insert(0, %r)\n"
             "from aetheris import tui\n"
             "key = tui.ask_the_driver('t', (), (), 'key > ', free_text=True, secret=True)\n"
             "print('GOT', repr(key))\n") % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, "-c", child])
    output = b""

    def pump(until):
        global output
        while until not in output:
            ready, _, _ = select.select([fd], [], [], 10)
            if not ready:
                return
            try:
                output += os.read(fd, 4096)
            except OSError:
                return

    pump(b"key > ")
    os.write(fd, b"sk-1\x1b[D\x1b[C23\r")
    pump(b"GOT")
    pump(b"\n")
    if b"GOT" not in output:
        os.kill(pid, 9)            # stuck waiting for keys it lost: fail, do not hang
    os.waitpid(pid, 0)
    text = output.decode(errors="replace")
    check("the key comes back whole", "GOT 'sk-123'" in text, text[-80:])
    check("and is never on the screen", "sk-1" not in text.split("GOT")[0], repr(text))
    check("where it is stars", "******" in text)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("secret input checks passed")
