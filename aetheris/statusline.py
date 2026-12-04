"""A line of the person's own over the mode line, drawn by a command they choose.

Claude Code's `statusLine` setting, read as it is: the command gets the session
as JSON on stdin and the first line it prints is shown. `STATUS_LINE_COMMAND`
is Aetheris's own; when it is empty and `CLAUDE_COMPAT` is on, the command in
`~/.claude/settings.json` is used, so one script serves both programs. A
project's `.claude/settings.json` is not read here: a command from a cloned
repository needs the trust question the hooks work adds.

The command runs off the prompt's thread, at most once per `INTERVAL`, and the
prompt is redrawn only when the line changed - so a steady line costs one run
per refresh and no redraws, rather than a loop that keeps the prompt busy.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time

from aetheris import __version__, config

INTERVAL = 0.3          # seconds a line is fresh for
TIMEOUT = 2.0           # seconds the command gets

# Set by `app`: what the session looks like right now, as the keys `payload`
# reads. And how to ask the prompt to draw again.
info = lambda: {}       # noqa: E731


def _invalidate() -> None:
    try:
        from prompt_toolkit.application.current import get_app_or_none
        app = get_app_or_none()
        if app is not None:
            app.invalidate()
    except Exception:
        pass


redraw = _invalidate
last_error = ""         # the latest failure, for `/doctor`; "" once it works

_lock = threading.Lock()
_line = ""
_fresh_until = 0.0
_running = False


def command() -> str:
    """The command to run, or "" for no status line."""
    if config.STATUS_LINE_COMMAND.strip():
        return config.STATUS_LINE_COMMAND.strip()
    if not config.CLAUDE_COMPAT:
        return ""
    path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            setting = json.load(handle).get("statusLine")
    except Exception:
        return ""
    if isinstance(setting, dict) and setting.get("type") == "command":
        return str(setting.get("command") or "").strip()
    return ""


def payload(state: dict) -> dict:
    """What the command is given: Claude Code's keys, plus Aetheris's mode."""
    cwd = state.get("cwd") or os.getcwd()
    return {
        "hook_event_name": "Status",
        "session_id": state.get("session_id", ""),
        "cwd": cwd,
        "model": {"id": state.get("model", ""),
                  "display_name": state.get("model_label") or state.get("model", "")},
        "workspace": {"current_dir": cwd, "project_dir": state.get("project_dir") or cwd},
        "context": {"used_tokens": state.get("used_tokens", 0), "window": state.get("window", 0)},
        "mode": state.get("mode", ""),
        "version": __version__,
    }


_SGR = re.compile(r"\x1b\[[0-9;]*m")
_ESCAPE = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)")


def _clean(text: str, width: int) -> str:
    """Colour kept; anything that moves the cursor or rings, out; cut to `width`."""
    out, shown, at = [], 0, 0
    while at < len(text) and shown < width:
        colour = _SGR.match(text, at)
        if colour:
            out.append(colour.group())
            at = colour.end()
            continue
        escape = _ESCAPE.match(text, at)
        if escape:
            at = escape.end()
            continue
        char = text[at]
        at += 1
        if char >= " " and char != "\x7f":
            out.append(char)
            shown += 1
    return "".join(out) + ("\x1b[0m" if "\x1b[" in "".join(out) else "")


def run(command_line: str, data: dict, timeout: float = TIMEOUT) -> str:
    """The command's first line, made safe to draw; "" if it failed. Never raises."""
    global last_error
    from aetheris import providers
    try:
        done = subprocess.run(command_line, shell=True, input=json.dumps(data),
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout,
                              env=providers.child_environment(), cwd=os.getcwd())
    except subprocess.TimeoutExpired:
        last_error = f"'{command_line}' took longer than {timeout:g}s"
        return ""
    except Exception as error:
        last_error = f"'{command_line}' could not start: {error}"
        return ""
    if done.returncode != 0:
        last_error = f"'{command_line}' exited {done.returncode}"
        return ""
    last_error = ""
    first = (done.stdout or "").splitlines()[0] if (done.stdout or "").strip() else ""
    return _clean(first, max(10, shutil.get_terminal_size().columns - 2))


def _refresh(command_line: str) -> None:
    global _line, _fresh_until, _running
    try:
        data = payload(info() or {})
    except Exception:
        data = payload({})
    line = run(command_line, data)
    with _lock:
        changed = line != _line
        _line = line
        _fresh_until = time.monotonic() + INTERVAL
        _running = False
    if changed:
        redraw()


def current() -> str:
    """The line to draw now. Starts one refresh in the background when stale."""
    global _line, _running
    command_line = command()
    with _lock:
        if not command_line:
            _line = ""
            return ""
        if not _running and time.monotonic() >= _fresh_until:
            _running = True
            threading.Thread(target=_refresh, args=(command_line,), daemon=True,
                             name="status-line").start()
        return _line
