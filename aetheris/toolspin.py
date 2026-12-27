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

import re
import sys
import threading
import time
from contextlib import contextmanager

from aetheris import config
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

# While the model thinks (`llm_client.stream_reply`, and the phone's page): a
# star that grows and shrinks again. \uFE0E keeps it text where it could be an emoji.
THINKING = ("·", "✢\uFE0E", "*\uFE0E", "✶\uFE0E", "✻\uFE0E", "✽\uFE0E",
            "✻\uFE0E", "✶\uFE0E", "*\uFE0E", "✢\uFE0E")

_KIND_OF = {
    **dict.fromkeys(("search_web", "find_files", "search_in_file", "find_symbol", "lsp",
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


# A command's own words say more than "Running": a test run and a build are
# the two that take long enough to be watched.
_TESTS = re.compile(r"\b(pytest|unittest|tox|nox|jest|vitest|mocha|rspec|ctest|phpunit"
                    r"|(npm|pnpm|yarn|bun|cargo|go|dotnet|mvn|gradle|make)\s+(run\s+)?test\w*)\b"
                    r"|\btests?/|\btest_\w+\.py")
_BUILDS = re.compile(r"\b(make|cmake|ninja|gcc|g\+\+|clang\+*|rustc|javac|tsc|webpack|vite\s+build"
                     r"|(cargo|go|dotnet|swift|zig)\s+build|(npm|pnpm|yarn|bun)\s+(run\s+)?build"
                     r"|mvn|gradle|py_compile|compileall)\b")


def kind_of(tool: str) -> str:
    return _KIND_OF.get(tool, "other")


def word_for(tool: str, arguments=None) -> tuple[str, tuple]:
    """The word and frames for `tool` called with `arguments`."""
    word, frames = KINDS[kind_of(tool)]
    command = arguments.get("command") if isinstance(arguments, dict) else None
    if kind_of(tool) == "run" and isinstance(command, str):
        if _TESTS.search(command):
            word = "Running tests"
        elif _BUILDS.search(command):
            word = "Compiling"
    return word, frames


_NAME = re.compile(r'"(?:name|tool_name|toolName|function_name|functionName)"\s*:\s*"([\w.-]+)"')


def partial_call(text: str, name: str = "") -> tuple[str, tuple, str]:
    """(word, frames, detail) for a tool call still being streamed.

    `text` is the call as far as it has arrived - the text after `<tool_call>`,
    or a native call's argument JSON - so nothing in it can be parsed yet;
    the name and the first detail are read out of it as they appear.
    """
    if not name:
        found = _NAME.search(text)
        name = found.group(1) if found else ""
    arguments = {}
    for key in _DETAIL_KEYS:
        found = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)', text)
        if found:
            arguments[key] = found.group(1).replace("\\n", "\n")
            break
    word, frames = word_for(name, arguments) if name else KINDS["other"]
    detail = _detail(arguments)
    size = len(text)
    if size >= 1000:
        detail = f"{detail} · {size / 1000:.1f}k chars".lstrip(" ·")
    return word, frames, detail


def _detail(arguments) -> str:
    if not isinstance(arguments, dict):
        return ""
    for key in _DETAIL_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().split("\n", 1)[0]
    return ""


# Calls that move to the background after a while, or on Ctrl+B
# (`background.run_or_move`, and `run_cmd`'s own wait) - and every `mcp__` one.
MOVABLE = {"run_cmd", "search_web", "get_url", "call_api", "lsp"}
HINT = "· Ctrl+B to background"


def elapsed(seconds: float) -> str:
    """How long, as the spinner says it: nothing under a second."""
    seconds = int(seconds)
    if seconds < 1:
        return ""
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


class _Spinner:
    def __init__(self, stream, word: str, frames: tuple, detail: str, hint: str = ""):
        self.real = stream
        self.word, self.frames, self.detail, self.hint = word, frames, detail, hint
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.drawn = False
        self.started = time.time()

    def _line(self, frame: str) -> str:
        # In cells: a line wider than the screen wraps, and `\r` then returns
        # to the wrapped row, so every frame after it started a new row.
        width = config.tw()
        took = elapsed(time.time() - self.started)
        word = f"{self.word} ({took})" if took else self.word
        hint = f"  {self.hint}" if self.hint else ""
        taken = sum(config.cell_width(char) for char in frame + word + hint)
        detail = config.clip_cells(self.detail, max(0, width - taken - 8))
        return (f"\r  {S.ACCENT}{frame}{S.R} {word}  {S.GRAY}{detail}{S.R}"
                f"{S.MUTED}{hint}{S.R}\033[K")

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
        self.target = spinner.real      # as the recorder names what it wraps: `screen._layers`

    def write(self, text) -> int:
        self._spinner.stop()
        return self._spinner.real.write(text)

    def __getattr__(self, name):
        return getattr(self._spinner.real, name)


_current = None          # the spinner of the tool running now, for `resume`


def turning() -> bool:
    """Whether a tool's spinner is running, drawn or about to be."""
    return _current is not None and not _current.stopped.is_set()


def resume(again: bool = True) -> None:
    """Draw the spinner again after something the tool printed stopped it - an
    approval question, answered. The time starts again here: how long the
    question waited for a person is not how long the tool has run. Not with
    `again=False`, for a line that was only printed past it."""
    spinner = _current
    if spinner is None or not spinner.stopped.is_set() or spinner.done:
        return
    with spinner.lock:
        if spinner.done:          # over meanwhile, when asked from another thread
            return
        spinner.stopped.clear()
        spinner.drawn = False
        if again:
            spinner.started = time.time()
    threading.Thread(target=spinner.run, daemon=True).start()


def _hint(tool: str, arguments) -> str:
    from aetheris import background
    if not (tool in MOVABLE or tool.startswith("mcp__")):
        return ""
    if tool == "run_cmd" and isinstance(arguments, dict) and \
            str(arguments.get("background") or "").strip().lower() in ("true", "1", "yes", "on"):
        return ""
    return HINT if background.movable() else ""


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
    global _current
    word, frames = word_for(tool, arguments)
    spinner = _Spinner(stream, word, frames, _detail(arguments), _hint(tool, arguments))
    spinner.done = False
    thread = threading.Thread(target=spinner.run, daemon=True)
    sys.stdout = _Guard(spinner)
    _current = spinner
    thread.start()
    try:
        yield
    finally:
        spinner.done = True
        _current = None
        spinner.stop()
        if isinstance(sys.stdout, _Guard) and sys.stdout._spinner is spinner:
            sys.stdout = stream
