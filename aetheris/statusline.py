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

import atexit
import json
import os
import re
import subprocess
import threading
import time

from aetheris import __version__, config

INTERVAL = 0.3          # seconds a line is fresh for
TIMEOUT = 2.0           # seconds the command gets
OUTPUT_BYTES = 64 * 1024        # the most that is read of what a command prints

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


_running_now: set = set()       # what `execute` has started and not seen the end of


@atexit.register
def _kill_running() -> None:
    from aetheris import shell_session
    for process in list(_running_now):
        shell_session.kill_process_tree(process)


def execute(command_line: str, data: dict, timeout: float, tail: bool = False) -> tuple:
    """(what the command printed, what went wrong), given `data` as JSON. Never raises.

    One that prints without end is stopped at `OUTPUT_BYTES`, which is no
    fault: what it printed so far is what it had to say. With `tail` it is run
    to its end, and the last `OUTPUT_BYTES` are kept. A daemon it leaves behind,
    which holds its output open for as long as it lives, is no fault either.
    """
    from aetheris import paths, providers, shell_session
    # Not from the current folder on Windows, unlike a command somebody types:
    # these run by themselves, and a cloned project may hold a `curl.bat`.
    environment = {**(providers.child_environment()), paths.NO_CURRENT_DIR: "1"}
    try:
        process = subprocess.Popen(
            command_line, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=environment, cwd=os.getcwd(),
            # Its own group, so a timeout takes what the shell started with it.
            start_new_session=(os.name != "nt"),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    except Exception as error:
        return "", f"could not start: {error}"
    _running_now.add(process)
    printed, over = bytearray(), threading.Event()

    def talk() -> None:
        try:
            process.stdin.write(json.dumps(data).encode("utf-8"))
            process.stdin.close()
        except OSError:
            pass                    # it does not read its input
        with process.stdout as pipe:
            while tail or len(printed) < OUTPUT_BYTES:
                more = os.read(pipe.fileno(), OUTPUT_BYTES if tail else OUTPUT_BYTES - len(printed))
                if not more or over.is_set():       # a daemon may go on for ever
                    break
                printed.extend(more)
                del printed[:-OUTPUT_BYTES]

    # On a thread, which is left behind when nothing can end the read: a child
    # in a session of its own is out of reach, and has the pipe too.
    ends = time.monotonic() + timeout
    reader = threading.Thread(target=talk, daemon=True, name="status-read")
    try:
        reader.start()
        reader.join(timeout)
        cut = not tail and len(printed) >= OUTPUT_BYTES
        late = reader.is_alive()
        over.set()
        if not late and not cut:
            try:
                process.wait(max(0.0, ends - time.monotonic()))
            except subprocess.TimeoutExpired:
                late = True             # it closed its output and went on
        if late or cut:
            shell_session.kill_process_tree(process)
            _reap(process)
            reader.join(0.2)
    except Exception as error:
        shell_session.kill_process_tree(process)
        _reap(process)
        return "", f"failed: {error}"
    finally:
        _running_now.discard(process)
    if process.returncode != 0 and not cut:
        return "", f"took longer than {timeout:g}s" if late else f"exited {process.returncode}"
    raw = bytes(printed)
    if tail and len(raw) >= OUTPUT_BYTES:
        raw = raw.partition(b"\n")[2] or raw    # not half a line, or half a character
    text, _, decoded = shell_session._decode_ready(raw, "utf-8")
    if not decoded:
        text = raw.decode(next(iter(shell_session._fallback_encodings()), "utf-8"), "replace")
    return text, ""


def run(command_line: str, data: dict, timeout: float = TIMEOUT) -> str:
    """The command's first line, made safe to draw; "" if it failed. Never raises."""
    global last_error
    stdout, problem = execute(command_line, data, timeout)
    last_error = f"'{command_line}' {problem}" if problem else ""
    first = stdout.splitlines()[0] if stdout.strip() else ""
    return _clean(first, max(10, config.tw() - 2))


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
