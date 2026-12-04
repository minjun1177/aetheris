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
_settings_cache: dict = {}


def command() -> str:
    """The command to run, or "" for no status line."""
    if config.STATUS_LINE_COMMAND.strip():
        return config.STATUS_LINE_COMMAND.strip()
    if not config.CLAUDE_COMPAT:
        return ""
    # Looked at no more than once a second: this runs on every redraw, and a
    # home on a network filesystem makes even a stat a round trip.
    now = time.monotonic()
    if now - _settings_cache.get("checked", -1.0) < 1.0:
        return _settings_cache.get("command", "")
    _settings_cache["checked"] = now
    path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    try:
        stat = os.stat(path)
    except OSError:
        _settings_cache.update(key=None, command="")
        return ""
    # Read again only when the file changed: this runs on every redraw.
    key = (path, stat.st_mtime_ns, stat.st_size)
    if _settings_cache.get("key") != key:
        found = ""
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                setting = json.load(handle).get("statusLine")
            if isinstance(setting, dict) and setting.get("type") == "command":
                found = str(setting.get("command") or "").strip()
        except Exception:
            pass
        _settings_cache.update(key=key, command=found)
    return _settings_cache["command"]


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
    """Colour kept; anything that moves the cursor or rings, out; cut to `width` cells."""
    from prompt_toolkit.utils import get_cwidth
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
            cells = get_cwidth(char)
            if shown + cells > width:
                break
            out.append(char)
            shown += cells
    return "".join(out) + ("\x1b[0m" if "\x1b[" in "".join(out) else "")


def _reap(process) -> None:
    try:
        process.wait(timeout=1)
    except Exception:
        pass


def run(command_line: str, data: dict, timeout: float = TIMEOUT) -> str:
    """The command's first line, made safe to draw; "" if it failed. Never raises."""
    global last_error
    from aetheris import providers
    try:
        process = subprocess.Popen(
            command_line, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            env=providers.child_environment(), cwd=os.getcwd(),
            # Its own group, so a timeout takes what the shell started with it.
            start_new_session=(os.name != "nt"),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    except Exception as error:
        last_error = f"'{command_line}' could not start: {error}"
        return ""
    try:
        stdout, _ = process.communicate(json.dumps(data), timeout=timeout)
    except subprocess.TimeoutExpired:
        from aetheris import shell_session
        shell_session.kill_process_tree(process)
        _reap(process)
        last_error = f"'{command_line}' took longer than {timeout:g}s"
        return ""
    except Exception as error:
        from aetheris import shell_session
        shell_session.kill_process_tree(process)
        last_error = f"'{command_line}' failed: {error}"
        return ""
    if process.returncode != 0:
        last_error = f"'{command_line}' exited {process.returncode}"
        return ""
    last_error = ""
    first = (stdout or "").splitlines()[0] if (stdout or "").strip() else ""
    return _clean(first, max(10, shutil.get_terminal_size().columns - 2))


def _refresh(command_line: str) -> None:
    global _line, _fresh_until, _running
    changed = False
    try:
        try:
            data = payload(info() or {})
        except Exception:
            data = payload({})
        line = run(command_line, data)
        with _lock:
            changed = line != _line
            _line = line
    finally:
        # Whatever happened, the next stale draw may try again.
        with _lock:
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
