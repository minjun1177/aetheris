"""Status line: a command of the person's choosing draws one line over the mode.

Claude Code's `statusLine` setting works as it is: the command gets the
session as JSON on stdin and its first line is shown. A command that hangs,
fails or prints escapes that move the cursor shows nothing harmful, and the
line is re-run only when stale and redrawn only when it changed - never a
loop that keeps the prompt busy.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="statusline-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="status-home-")
FAKE_HOME = tempfile.mkdtemp(prefix="status-userhome-")
from aetheris import config  # noqa: E402

config.SAVE_CHAT_HISTORY = False

from aetheris import doctor, paths, shell_session, statusline  # noqa: E402

failures = []
PY = f'"{sys.executable}"'


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


payload = statusline.payload({"model": "m1", "model_label": "Model One", "mode": "plan",
                              "cwd": "/x", "session_id": "s1", "used_tokens": 10, "window": 100})
check("payload has Claude Code's keys",
      payload["model"] == {"id": "m1", "display_name": "Model One"}
      and payload["workspace"]["current_dir"] == "/x" and payload["session_id"] == "s1"
      and payload["mode"] == "plan" and payload["context"] == {"used_tokens": 10, "window": 100},
      json.dumps(payload))

show = (f'{PY} -c "import sys,json; d=json.load(sys.stdin); '
        f'print(d[\'model\'][\'id\'] + \'|\' + d[\'mode\'])"')
line = statusline.run(show, payload)
check("the command sees the payload", line == "m1|plan", repr(line))
check("only the first line", statusline.run(f'{PY} -c "print(1); print(2)"', {}) == "1")
started = time.monotonic()
check("a command that hangs shows nothing",
      statusline.run(f'{PY} -c "import time; time.sleep(5)"', {}, timeout=0.5) == "")
check("and is given up on quickly", time.monotonic() - started < 3)
if os.name != "nt":
    marker = f"orphan-check-{os.getpid()}"
    statusline.run(f'sh -c "sleep 37 # {marker}" ; echo done', {}, timeout=0.5)
    time.sleep(0.3)
    left = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()
    check("a command that times out leaves nothing running", not left, repr(left))
check("a failing command shows nothing",
      statusline.run(f'{PY} -c "import sys; print(1); sys.exit(3)"', {}) == "")
shown = statusline.run(f'{PY} -c "print(chr(27)+\'[2J\'+chr(27)+\'[1mbold\'+chr(7))"', {})
check("cursor and screen escapes are removed, colour kept",
      "\x1b[2J" not in shown and "\x07" not in shown and "\x1b[1mbold" in shown, repr(shown))

print("\n--- execute: all of what it printed, and what went wrong ---")
started = time.monotonic()
said = statusline.execute(f'{PY} -c "while True: print(1)"', {}, 8)
check("an endless output is cut at its limit, and is no fault",
      len(said[0]) == statusline.OUTPUT_BYTES and said[1] == "" and time.monotonic() - started < 6,
      f"{len(said[0])} {said[1]}")
said = statusline.execute(f'{PY} -c "for n in range(30000): print(n)"', {}, 8, tail=True)
check("asked for the end of a long output, it gives the end",
      said[0].splitlines()[-1] == "29999" and len(said[0]) <= statusline.OUTPUT_BYTES, said[0][-20:])
real_fallback, shell_session._fallback_encodings = shell_session._fallback_encodings, lambda: ["cp949"]
garbled = []
for count in (30001, 30002, 30003):     # each cuts the text at another byte
    said = statusline.execute(f'{PY} -X utf8 -c "for n in range({count}): print(\'한글 로그 줄\', n)"',
                              {}, 20, tail=True)
    if said[0].splitlines()[-1:] != [f"한글 로그 줄 {count - 1}"]:
        garbled.append((count, said[0][-30:]))
shell_session._fallback_encodings = real_fallback
check("an end that starts inside a character is still read as what it is", not garbled, str(garbled))
check("one that closes its output and goes on is given up on",
      statusline.execute(f'{PY} -c "import os,time; os.close(1); time.sleep(30)"', {}, 1)
      == ("", "took longer than 1s"))
if os.name != "nt":
    # A child in a session of its own is out of reach of the kill, and holds
    # the pipe: reading to its end waited for as long as the child lived.
    # Started by Python: macOS has no `setsid` command.
    leave = os.path.join(tempfile.gettempdir(), "leave.py")
    with open(leave, "w", encoding="utf-8") as handle:
        handle.write("import subprocess, sys\n"
                     "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[3]],\n"
                     "                 start_new_session=sys.argv[2] == 'own')\nprint('hi')\n")

    def alive(mark):
        return subprocess.run(["pgrep", "-f", mark], capture_output=True, text=True).stdout.split()

    started = time.monotonic()
    said = statusline.execute(f'{PY} {leave} "import time; time.sleep(6)" own {marker}-a', {}, 1.5)
    check("a daemon it leaves behind holds nothing up, and what it printed counts",
          said == ("hi\n", "") and time.monotonic() - started < 4, f"{said} {time.monotonic() - started:.1f}s")
    said = statusline.execute(f'{PY} {leave} "import time; time.sleep(60)" group {marker}-b', {}, 1.5)
    time.sleep(0.3)
    check("a child that is no daemon is ended, though the command itself is long gone",
          said == ("hi\n", "") and not alive(f"{marker}-b"), f"{said} {alive(f'{marker}-b')}")
    before = threading.active_count()
    said = statusline.execute(f'{PY} {leave} "while True: print(1)" own {marker}-c', {}, 1.5, tail=True)
    time.sleep(0.7)
    check("one that prints for ever is not listened to for ever, and ends for want of a reader",
          threading.active_count() <= before and not said[1] and not alive(f"{marker}-c"),
          f"{threading.active_count()} {before} {said[1]} {alive(f'{marker}-c')}")
    for left in alive(f"{marker}-[abc]"):
        os.kill(int(left), 9)
said = statusline.execute(f'{PY} -c "import os; print(os.environ[\'{paths.NO_CURRENT_DIR}\'])"', {}, 8)
check("Windows is told not to take a program from the project's folder", said == ("1\n", "")
      or said[0].strip() == "1", str(said))
real_fallback, shell_session._fallback_encodings = shell_session._fallback_encodings, lambda: ["cp949"]
said = statusline.execute(f'{PY} -c "import sys; sys.stdout.buffer.write(\'한글\'.encode(\'cp949\'))"', {}, 8)
shell_session._fallback_encodings = real_fallback
check("a console that does not speak UTF-8 is still read", said[0] == "한글", str(said))
if os.name != "nt":
    # The mark is on the shell and on what it starts: ending the first alone is not enough.
    hang = f'{PY} -c "import time; time.sleep(41)" {marker}-exit; true'
    code = (f"import sys, threading, time; sys.path.insert(0, {ROOT!r})\n"
            "from aetheris import statusline\n"
            f"threading.Thread(target=statusline.execute, args=({hang!r}, {{}}, 30), "
            "daemon=True).start()\ntime.sleep(1)")
    subprocess.run([sys.executable, "-c", code], timeout=30)
    time.sleep(0.3)
    left = subprocess.run(["pgrep", "-f", f"{marker}-exit"], capture_output=True, text=True).stdout.split()
    check("leaving while one runs leaves nothing running", not left, repr(left))

print("\n--- which command ---")
os.environ["HOME"] = os.environ["USERPROFILE"] = FAKE_HOME
os.makedirs(os.path.join(FAKE_HOME, ".claude"))
with open(os.path.join(FAKE_HOME, ".claude", "settings.json"), "w", encoding="utf-8") as handle:
    json.dump({"statusLine": {"type": "command", "command": "echo hi"}}, handle)
check("Claude Code's statusLine is used when ours is empty", statusline.command() == "echo hi",
      repr(statusline.command()))
config.STATUS_LINE_COMMAND = "echo ours"
check("ours wins over it", statusline.command() == "echo ours")
config.STATUS_LINE_COMMAND = ""
config.CLAUDE_COMPAT = False
check("compat off: Claude Code's is not read", statusline.command() == "")
config.CLAUDE_COMPAT = True

print("\n--- reading settings once ---")
import builtins  # noqa: E402
opened = []
real_open = builtins.open
builtins.open = lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1]
try:
    for _ in range(20):
        statusline.command()
finally:
    builtins.open = real_open
stats = []
real_stat = os.stat
os.stat = lambda f, *a, **k: (stats.append(str(f)), real_stat(f, *a, **k))[1]
try:
    for _ in range(20):
        statusline.command()
finally:
    os.stat = real_stat
check("and not even looked at on every redraw", sum("settings.json" in f for f in stats) <= 1,
      str(len(stats)))
statusline._settings_cache.pop("checked", None)
check("Claude Code's settings are read once, not on every redraw",
      sum("settings.json" in f for f in opened) <= 1, str(len(opened)))
with open(os.path.join(FAKE_HOME, ".claude", "settings.json"), "w", encoding="utf-8") as handle:
    json.dump({"statusLine": {"type": "command", "command": "echo changed-and-longer"}}, handle)
check("and again once the file changes", statusline.command() == "echo changed-and-longer",
      repr(statusline.command()))

print("\n--- wide characters ---")
from prompt_toolkit.utils import get_cwidth  # noqa: E402
cut = statusline._clean("한국어 상태줄 " * 10, 40)
check("a Korean line is cut by cells, not characters", get_cwidth(cut) <= 40, str(get_cwidth(cut)))

print("\n--- a refresh that blows up ---")
statusline._running = True             # as `current` leaves it when it starts one
real_payload = statusline.payload
statusline.payload = lambda state: (_ for _ in ()).throw(RuntimeError("boom"))
statusline.run, real_run = (lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))), statusline.run
try:
    try:
        statusline._refresh("echo x")
    except RuntimeError:
        pass
finally:
    statusline.payload, statusline.run = real_payload, real_run
check("a refresh that raises does not leave the line stuck", statusline._running is False)
statusline._fresh_until = 0.0         # so the next section starts from a stale line

print("\n--- refreshing, without a loop ---")
runs, redraws = [], []
statusline.redraw = lambda: redraws.append(1)
statusline.info = lambda: {"model": "m", "mode": "manual", "cwd": "/"}
config.STATUS_LINE_COMMAND = f'{PY} -c "print(\'steady\')"'
statusline._run_real, statusline.run = statusline.run, (
    lambda command, data, timeout=2.0: runs.append(1) or statusline._run_real(command, data, timeout))
check("nothing is shown before the first run", statusline.current() == "")
time.sleep(1.5)
check("the first run fills the line", statusline.current() == "steady", repr(statusline.current()))
for _ in range(10):
    statusline.current()
check("calls within the refresh interval do not re-run it", len(runs) <= 2, str(len(runs)))
time.sleep(2)
statusline.current()
time.sleep(1.5)
check("an unchanged line is not redrawn again", len(redraws) == 1, str(len(redraws)))
config.STATUS_LINE_COMMAND = ""
config.CLAUDE_COMPAT = False
check("no command: no line", statusline.current() == "")
config.CLAUDE_COMPAT = True

print("\n--- in the prompt ---")
from aetheris import app, modes  # noqa: E402
statusline.run = statusline._run_real
statusline._line = ""
check("no status line: the toolbar is the mode line alone", app._toolbar() == modes.status_line())
statusline._line = "mine"
statusline._fresh_until = time.monotonic() + 60
config.STATUS_LINE_COMMAND = "echo mine"
check("with one: it sits over the mode line", app._toolbar() == "  mine\n" + modes.status_line(),
      repr(app._toolbar()))
config.STATUS_LINE_COMMAND = ""


class Chat:
    session_id = "sess-1"
    messages = [{"role": "user", "content": "hello"}]


state = app._status_info(Chat())
check("the session is described from the chat",
      state["session_id"] == "sess-1" and state["mode"] == modes.current()
      and state["used_tokens"] > 0 and state["window"] > 0 and state["model"], repr(state))

print("\n--- doctor ---")
config.STATUS_LINE_COMMAND = f'{PY} -c "import sys; sys.exit(2)"'
statusline.run = statusline._run_real
statusline.run(config.STATUS_LINE_COMMAND, {})
lines = doctor.checks(probe_provider=False)
check("doctor reports a failing status line command",
      any(line.name == "statusline" and line.status == "warn" for line in lines),
      repr([line for line in lines if line.name == "statusline"]))
config.STATUS_LINE_COMMAND = ""

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("status line checks passed")
