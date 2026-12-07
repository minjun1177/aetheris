"""Vim mode: `/set VIM_MODE on` gives the prompt vi keys, and nothing else moves.

The prompt is the real one `app` builds, driven through a pipe: Esc then `0x`
deletes the first character, Shift+Tab still cycles the permission mode in
insert mode, and the toolbar names the vi state.
"""
import atexit
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="vim_mode-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="vim-home-")
from aetheris import config  # noqa: E402

config.SAVE_CHAT_HISTORY = False
config.CHANNEL_ENABLED = False

from aetheris import app, modes  # noqa: E402
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def typed(keys):
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        session = app._prompt_session(input=pipe, output=DummyOutput())
        return session.prompt("> ")


check("VIM_MODE is a /set switch defaulting off",
      "VIM_MODE" in config.settable() and config.VIM_MODE is False)

check("off: Esc then 0x is not a vi command",
      typed("abc\x1b0x\r") != "bc")

config.VIM_MODE = True
result = typed("abc\x1b0x\r")
check("normal-mode 0x deletes the first character", result == "bc", repr(result))

before = modes.current()
typed("hi\x1b[Z\r")
check("shift+tab still cycles the mode in insert mode", modes.current() != before,
      f"{before} -> {modes.current()}")
modes.set_mode(before) if hasattr(modes, "set_mode") else None

check("toolbar outside a prompt has no vi prefix", "INSERT" not in modes.status_line())

import threading  # noqa: E402
import time  # noqa: E402

seen = []
with create_pipe_input() as pipe:
    session = app._prompt_session(input=pipe, output=DummyOutput())
    session.app.after_render += lambda _app: seen.append(modes.status_line())
    thread = threading.Thread(target=session.prompt, args=("> ",), daemon=True)
    thread.start()
    # Paced like a person, so the prompt renders between keys.
    for pause, keys in ((0.3, "x"), (0.3, "\x1b"), (0.6, "i"), (0.3, "\r")):
        time.sleep(pause)
        pipe.send_text(keys)
    thread.join(5)
check("toolbar names the vi state while the prompt is open",
      any("INSERT" in line for line in seen) and any("NORMAL" in line for line in seen),
      repr(seen[-3:]))

with create_pipe_input() as pipe:
    pipe.send_text("abc\x1b0x\r")
    session = app._prompt_session(input=pipe, output=DummyOutput())
    config.VIM_MODE = False
    app._apply_vim_mode(session)
    result = session.prompt("> ")
check("/set VIM_MODE off applies to an open session", result != "bc", repr(result))

config.VIM_MODE = False
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("vim mode checks passed")
