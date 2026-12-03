"""A spinner while a tool runs, drawn differently for each kind of work.

The thinking spinner (`llm_client.stream_reply`) turns while the model is
answering; nothing turned while a tool ran, so a slow `run_cmd` or a big
`search_web` looked exactly like a hang. This draws one line - a small
animation for the kind of work, a word, and what it is working on - and takes
it away again when the tool is done.

Two rules keep it from ever getting in the way:

* It waits `DELAY` before drawing anything, so a fast tool shows nothing.
* The first thing the tool itself prints stops it for good. `sys.stdout` is
  wrapped while the tool runs, and a write clears the spinner's line before it
  goes through - so an approval box, a question or a command's output is never
  drawn over, and never has a frame left in it.
"""

import shutil
import sys
import threading
from contextlib import contextmanager

from aetheris.config import S

DELAY = 0.3
INTERVAL = 0.12

# (word, frames) per kind. Every frame of a kind has the same width.
KINDS = {
    "search": ("Searching", ("●···", "·●··", "··●·", "···●", "··●·", "·●··")),
    "read": ("Reading", ("━───", "─━──", "──━─", "───━", "──━─", "─━──")),
    "write": ("Writing", ("▪   ", "▪▪  ", "▪▪▪ ", "▪▪▪█", "▪▪▪ ", "▪▪  ")),
    "run": ("Running", ("○○○○", "●○○○", "●●○○", "●●●○", "●●●●", "○●●●", "○○●●", "○○○●")),
    "other": ("Working", ("◐", "◓", "◑", "◒")),
}

_KIND_OF = {
    **dict.fromkeys(("search_web", "find_files", "search_in_file", "find_symbol",
                     "query_ast_node", "get_code_skeleton"), "search"),
    **dict.fromkeys(("read_file", "read_notebook", "list_dir", "view_image", "get_url",
                     "read_background", "git_status", "git_diff"), "read"),
    **dict.fromkeys(("write_file", "edit_file", "multi_edit", "edit_notebook", "delete_file",
                     "copy_file", "move_file", "create_dir"), "write"),
    **dict.fromkeys(("run_cmd", "run_python", "send_input"), "run"),
}

# These are a question to the person; there is nothing to wait for but them.
_QUIET = {"get_user_input", "submit_plan_for_approval"}

_DETAIL_KEYS = ("filepath", "path", "dirpath", "query", "url", "command", "pattern",
                "symbol", "edits", "src")


def kind_of(tool: str) -> str:
    return _KIND_OF.get(tool, "other")


def _detail(arguments) -> str:
    if not isinstance(arguments, dict):
        return ""
    for key in _DETAIL_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().split("\n", 1)[0]
    return ""


class _Spinner:
    def __init__(self, stream, word: str, frames: tuple, detail: str):
        self.real = stream
        self.word, self.frames, self.detail = word, frames, detail
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.drawn = False

    def _line(self, frame: str) -> str:
        width = shutil.get_terminal_size((80, 24)).columns
        room = max(0, width - len(frame) - len(self.word) - 8)
        detail = self.detail if len(self.detail) <= room else self.detail[:max(0, room - 1)] + "…"
        return f"\r  {S.ACCENT}{frame}{S.R} {self.word}  {S.GRAY}{detail}{S.R}\033[K"

    def run(self) -> None:
        if self.stopped.wait(DELAY):
            return
        at = 0
        while True:
            with self.lock:
                if self.stopped.is_set():
                    return
                self.real.write(self._line(self.frames[at % len(self.frames)]))
                self.real.flush()
                self.drawn = True
            at += 1
            if self.stopped.wait(INTERVAL):
                return

    def stop(self) -> None:
        with self.lock:
            if self.stopped.is_set():
                return
            self.stopped.set()
            if self.drawn:
                self.real.write("\r\033[K")
                self.real.flush()


class _Guard:
    """`sys.stdout` while a tool runs: the first write stops the spinner."""

    def __init__(self, spinner: _Spinner):
        self._spinner = spinner

    def write(self, text) -> int:
        self._spinner.stop()
        return self._spinner.real.write(text)

    def __getattr__(self, name):
        return getattr(self._spinner.real, name)


@contextmanager
def running(tool: str, arguments=None):
    """Spin, for the kind of work `tool` does, while the body runs."""
    from aetheris import config
    stream = sys.stdout
    # `sys.stdout` is swapped, which only the main thread may do safely; and a
    # sub-agent's calls run inside its parent's, which is spinning already.
    if (tool in _QUIET or config.SUBAGENT_DEPTH
            or threading.current_thread() is not threading.main_thread()
            or not getattr(stream, "isatty", lambda: False)()):
        yield
        return
    word, frames = KINDS[kind_of(tool)]
    spinner = _Spinner(stream, word, frames, _detail(arguments))
    thread = threading.Thread(target=spinner.run, daemon=True)
    sys.stdout = _Guard(spinner)
    thread.start()
    try:
        yield
    finally:
        spinner.stop()
        if isinstance(sys.stdout, _Guard) and sys.stdout._spinner is spinner:
            sys.stdout = stream
