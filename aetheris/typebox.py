"""The line being typed, kept at the bottom of the terminal while a turn runs.

Between turns prompt_toolkit draws the prompt. While one runs the program
prints, so nothing was there to type at: the keys were kept, unseen. Here the
last rows of the terminal are taken out of what scrolls (DECSTBM) and the same
box is drawn on them by position, as the sidebar draws its panel. What is
printed scrolls above it, into the scrollback as before.

- **One reader.** A thread reads the keyboard for the whole turn, so a key is
  heard while a tool holds the event loop too. What a phase does with Ctrl+O,
  Ctrl+B and Esc is given with `handling`; the rest goes to `tui._typed`.
- **A question has the terminal to itself.** `aside` takes the box off, gives
  the rows back and the keyboard too, for as long as something is asked.
- **Nothing is written in the middle of something else.** Everything here is
  drawn with `screen.ledger.lock` held, which `screen.Recorder` writes under.

Not on a terminal that cannot be drawn on by position: there `tui.watch_keys`
and `tui.watch_move_key` read the keys as before. On a very low one the keys
are read here and the box is not drawn, until the terminal is higher.
"""
import atexit
import codecs
import contextlib
import os
import re
import shutil
import signal
import sys
import threading

from aetheris import config
from aetheris.config import S

MIN_ROWS = 14                 # a lower terminal keeps its rows for the answer
POLL = 0.1                    # seconds between looks at the size and the mode
ESCAPE_WAIT = 0.05            # ... a trailing Esc waits for the rest of a sequence

bottom = lambda: ""           # noqa: E731 - the rows under the box; set by `app`

_state = threading.RLock()    # who may read the keyboard; held while a key is acted on
_open = False                 # a turn is running with the box on
_asides = 0                   # questions that have the terminal now
_shown = None                 # (columns, lines, rows) it was drawn for, or None
_drawn: list = []
_handlers: dict = {}
_keyboard = None              # what puts the terminal's own line editing back
_reader = None
_loop = None

_UNFINISHED = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*|O)?\Z")


def active() -> bool:
    return _open


def shown() -> bool:
    return _shown is not None


def _rows() -> list:
    """The box, a rule on either side of the line, as `app`'s prompt has it."""
    from aetheris import tui
    width = config.tw()
    rule = config._hr(width=width)
    typed = "".join(" " if char < " " else char for char in tui.typed_ahead)
    room, tail = max(1, width - 6), ""
    for char in reversed(typed):          # the end of it, which is where it is typed
        room -= config.cell_width(char)
        if room < 0:
            break
        tail = char + tail
    if tail != typed:
        tail = "…" + tail[1:]
    line = f"  {S.USER_CLR}{S.BOLD}❯{S.R} {tail}\033[7m \033[0m"
    under = [config.wrap_cells(row, width)[0] for row in bottom().split("\n") if row]
    return [rule, line, rule, *under]


def _out():
    return sys.__stdout__


def _beside(text: str) -> str:
    """`text`, which may scroll, with the sidebar taken off the rows it moves."""
    from aetheris import sidebar
    if not config.sidebar_shown():
        return text
    return sidebar.SYNC_ON + sidebar.clear() + text + sidebar.paint() + sidebar.SYNC_OFF


def paint(rows: list | None = None) -> str:
    """The box drawn at its place, the cursor put back where it was."""
    global _drawn
    if _shown is None:
        return ""
    _, lines, height = _shown
    _drawn = (_rows() if rows is None else rows)[:height]
    top, width = lines - height + 1, config.tw()
    return "\0337" + "".join(
        f"\033[{top + at};1H\033[0m\033[{width}X{_drawn[at] if at < len(_drawn) else ''}"
        for at in range(height)) + "\0338"


def _show() -> None:
    """Make room under the cursor, keep it out of what scrolls, and draw there."""
    global _shown
    size = shutil.get_terminal_size()
    rows = _rows()
    if size.lines < MIN_ROWS or not _open or _asides:
        return
    height = len(rows)
    _shown = (size.columns, size.lines, height)
    # A paste comes marked as one (2004), so that its lines are not Enters.
    # Down with IND, which scrolls at the last row and keeps the column. Setting
    # the margins moves the cursor to the top, so it is saved around that.
    _out().write(_beside("\033D" * height + f"\033[{height}A"
                         + f"\0337\033[1;{size.lines - height}r\0338\033[?25l\033[?2004h" + paint(rows)))
    _out().flush()


def _hide() -> None:
    global _shown
    if _shown is None:
        return
    _, lines, height = _shown
    _shown = None
    _out().write("\0337\033[r" + "".join(
        f"\033[{row};1H\033[0m\033[{config.tw()}X" for row in range(lines - height + 1, lines + 1))
        + "\0338\033[?25h\033[?2004l")
    _out().flush()


def refresh() -> None:
    """Draw the box again if what it says has changed, or the terminal has."""
    from aetheris import screen
    with screen.ledger.lock:
        if _shown is None:
            if _open and not _asides:
                _show()                       # the terminal was too low, and may not be now
            return
        size, rows = shutil.get_terminal_size(), _rows()
        if (size.columns, size.lines, len(rows)) != _shown:
            _relay()
        elif rows != _drawn:
            _out().write(paint(rows))
            _out().flush()


def _relay() -> None:
    """The terminal is another size: the box is under the cursor wherever the
    terminal moved it to, so everything there goes, and it is drawn anew."""
    global _shown
    _shown = None
    _out().write("\0337\033[r\0338\033[J\033[?25h")
    _show()


# ---------------------------------------------------------------------------
# the keyboard
# ---------------------------------------------------------------------------

def _take_keyboard():
    """No echo and no line editing until the returned call; Ctrl+C still a signal.

    Ctrl+Z is not: a program stopped here would leave the shell with rows that
    do not scroll and no cursor. The prompt does not stop on it either."""
    if config.CURRENT_OS == "Windows":
        return lambda: None               # the console echoes nothing nobody reads
    import termios
    fd = sys.stdin.fileno()
    before, quiet = termios.tcgetattr(fd), termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ICANON | termios.ECHO)
    quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
    off = os.fpathconf(fd, "PC_VDISABLE")
    for name in ("VSUSP", "VDSUSP"):          # the second is BSD's Ctrl+Y
        if hasattr(termios, name):
            quiet[6][getattr(termios, name)] = bytes([off])
    termios.tcsetattr(fd, termios.TCSANOW, quiet)
    return lambda: termios.tcsetattr(fd, termios.TCSADRAIN, before)


def _keys(decoder, wait: float) -> str:
    """What was pressed, "" after `wait` seconds of nothing. Read with `_state`
    held and only while nothing is asked, so a question's keys stay its own."""
    if config.CURRENT_OS == "Windows":
        from aetheris import tui
        with _state:
            keys = "" if _asides or not _open else tui.console_keys()
        if not keys:
            _pause.wait(min(wait, 0.05))
        return keys
    import select
    fd = sys.stdin.fileno()
    if _asides or not select.select([fd], [], [], wait)[0]:
        if _asides:
            _pause.wait(wait)
        return ""
    with _state:
        if _asides or not _open or not select.select([fd], [], [], 0)[0]:
            return ""
        return decoder.decode(os.read(fd, 1024))


_pause = threading.Event()        # set to end the reader's waits: the turn is over


def _read() -> None:
    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    held = ""
    while _open:
        try:
            keys = _keys(decoder, ESCAPE_WAIT if held else POLL)
            if not keys and not held:
                refresh()
                continue
            text, waiting = held + keys, bool(keys)
            held = ""
            cut = _UNFINISHED.search(text) if waiting else None
            if cut:                       # an arrow key can arrive in two reads
                held, text = text[cut.start():], text[:cut.start()]
            if text:
                _press(text)
                refresh()
        except (OSError, ValueError):
            return                        # no terminal any more


def _press(text: str) -> None:
    from aetheris import tui
    with _state:
        if "\x02" in text:
            _handlers.get("ctrl_b", lambda: None)()
            text = text.replace("\x02", "")
        if text:
            tui._typed(text, _handlers.get("ctrl_o", lambda: None), _handlers.get("escape", _stop_turn))


def _stop_turn() -> None:
    """Esc where no reply is streaming - a tool at work, a request not answered
    yet: what Ctrl+C does there, without counting as one."""
    from aetheris import tui
    if not tui.can_stop() or tui.escaped:
        return
    tui.escaped = True
    # Raised as a signal, not with `_thread.interrupt_main`: that one does not
    # end a wait the main thread is in.
    if hasattr(signal, "pthread_kill"):
        signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
    else:
        signal.raise_signal(signal.SIGINT)


def handling(**handlers):
    """Give keys (`ctrl_o`, `ctrl_b`, `escape`) something to do, called on the
    reader's thread. Returns what takes it away again."""
    before = {name: _handlers.get(name) for name in handlers}
    _handlers.update(handlers)

    def stop() -> None:
        for name, handler in before.items():
            if handler is None:
                _handlers.pop(name, None)
            else:
                _handlers[name] = handler
    return stop


# ---------------------------------------------------------------------------
# a turn
# ---------------------------------------------------------------------------

def open_box() -> None:
    """Keep the box on screen from here to `close_box`: one turn."""
    global _open, _asides, _keyboard, _reader
    from aetheris import screen, tui
    try:
        if _open or not config.sidebar_capable() or not sys.stdin or not sys.stdin.isatty():
            return
        _keyboard = _take_keyboard()
    except Exception:
        return                            # no terminal to read is not a failure
    # A Ctrl+C in the middle of `aside` may have left its count behind.
    _open, _asides, tui._pasting = True, 0, None
    _pause.clear()
    _handlers.clear()
    with screen.ledger.lock:
        _show()
    _reader = threading.Thread(target=_read, name="typebox", daemon=True)
    _reader.start()


def close_box() -> None:
    global _open, _keyboard
    from aetheris import screen
    if not _open:
        return
    _open = False
    _pause.set()
    with _state, screen.ledger.lock:
        _hide()
    if _reader is not threading.current_thread():
        _reader.join(1)
    if _keyboard is not None:
        with contextlib.suppress(Exception):
            _keyboard()
        _keyboard = None


@contextlib.contextmanager
def aside():
    """The box off the screen, and the keyboard as the terminal has it, while a
    question is asked. Nests, and from any thread."""
    global _asides, _keyboard
    from aetheris import screen
    if not _open:
        yield
        return
    counted = False
    try:
        with _state:
            _asides, counted = _asides + 1, True
            if _asides == 1:
                with screen.ledger.lock:
                    _hide()
                if _keyboard is not None:
                    _keyboard()
        yield
    finally:
        with _state:
            _asides = max(0, _asides - counted)
            if not _asides and _open:
                with contextlib.suppress(Exception):
                    _keyboard = _take_keyboard()
                with screen.ledger.lock:
                    _show()


atexit.register(close_box)
