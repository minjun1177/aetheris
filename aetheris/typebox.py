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
- **The cursor is in the box.** An input method draws the syllable it is still
  composing at the cursor, wherever that is. Where the output goes on is kept
  with DECSC, and gone back to for each write (`between`).
- **The wheel scrolls what is above the box**, as at the prompt: the terminal's
  own scrolling would carry the box and the sidebar off with it. What is
  printed meanwhile is held back, and written on the way back to the bottom.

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
_marked = True                # the terminal marks a paste, and reports the mouse, in the keys
_held = None                  # what was printed while the view is scrolled back, or None
_held_at = 0                  # `ledger.count` when the view was last put right
_unseen = 0                   # rows printed since it was scrolled back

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
    line = f"  {S.USER_CLR}{S.BOLD}❯{S.R} {tail}"
    under = [config.wrap_cells(row, width)[0] for row in bottom().split("\n") if row]
    if _held is not None:
        under[-1:] = [f"  {S.WARN}⇡ scrolled back{S.GRAY} · the answer waits below · any key goes to it{S.R}"]
    return [rule, line, rule, *under]


def _park() -> str:
    """The cursor put behind what is typed."""
    _, lines, height = _shown
    typed = config._ESCAPE.sub("", _drawn[1])
    return f"\033[{lines - height + 2};{sum(map(config.cell_width, typed)) + 1}H\033[?25h"


def between(text: str) -> str:
    """`text` as it is written with the box up: where the output goes on."""
    return text if _shown is None else "\033[?25l\0338" + text + "\0337" + _park()


def _out():
    return sys.__stdout__


def paint(rows: list | None = None) -> str:
    """The box drawn at its place, the cursor in it."""
    global _drawn
    if _shown is None:
        return ""
    _, lines, height = _shown
    _drawn = (_rows() if rows is None else rows)[:height]
    top, width = lines - height + 1, config.tw()
    return "\033[?25l" + "".join(
        f"\033[{top + at};1H\033[0m\033[{width}X{_drawn[at] if at < len(_drawn) else ''}"
        for at in range(height)) + _park()


# A paste comes marked as one (2004), so that its lines are not Enters. The
# mouse as the prompt has it: buttons, a drag, and the wheel (1000, 1002, 1006).
_PASTES, _MOUSE = "\033[?2004", "\033[?1000{0}\033[?1002{0}\033[?1006{0}"


def _keep_out(rows: list, size) -> str:
    """From the cursor where the output goes on: the last rows are the box's."""
    global _shown
    height = len(rows)
    _shown = (size.columns, size.lines, height)
    # Setting the margins moves the cursor to the top, so it is saved first.
    return (f"\0337\033[1;{size.lines - height}r" + _PASTES + "h"
            + (_MOUSE.format("h") if _marked and config.MOUSE_SELECT else "") + paint(rows))


def _show() -> None:
    """Make room under the cursor, keep it out of what scrolls, and draw there."""
    from aetheris import sidebar
    size = shutil.get_terminal_size()
    if size.lines < MIN_ROWS or not _open or _asides:
        return
    rows, beside = _rows(), config.sidebar_shown()
    # Down with IND, which scrolls at the last row and keeps the column.
    _out().write((sidebar.clear() if beside else "") + "\033D" * len(rows) + f"\033[{len(rows)}A"
                 + (sidebar.paint() if beside else "") + _keep_out(rows, size))
    _out().flush()


def _hide() -> None:
    global _shown
    if _shown is None:
        return
    _to_the_bottom()
    _, lines, height = _shown
    _shown = None
    _out().write("\033[?25l" + "".join(
        f"\033[{row};1H\033[0m\033[{config.tw()}X" for row in range(lines - height + 1, lines + 1))
        + "\033[r\0338\033[?25h" + _PASTES + "l" + _MOUSE.format("l"))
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
    """The terminal is another size. Where it moved things to is not known, so
    the last rows that fit are drawn again from the record, and the box."""
    global _shown
    from aetheris import sidebar
    _to_the_bottom()
    _shown = None
    size, rows = shutil.get_terminal_size(), _rows()
    boxed = size.lines >= MIN_ROWS
    text = "\033[?25l\033[r\033[H\033[J" + _output(size.lines - (len(rows) if boxed else 0))
    if config.sidebar_shown():
        text += sidebar.paint()
    _out().write(text + (_keep_out(rows, size) if boxed
                         else "\033[?25h" + _PASTES + "l" + _MOUSE.format("l")))
    _out().flush()


def _output(room: int) -> str:
    """The last of what was printed drawn on the first `room` rows, the cursor
    left where it goes on."""
    from aetheris import screen
    ledger = screen.ledger
    last = list(ledger.rows)[-(room - 1):]
    return ("\033[?7l" + "".join(
        f"\033[{at + 1};1H\033[0m\033[{config.tw()}X"
        + (last[at].raw if at < len(last) else ledger._opened + ledger._raw if at == len(last) else "")
        for at in range(room))
        + f"\033[?7h\033[{len(last) + 1};{ledger._used + 1}H\033[0m{ledger._sgr}")


# ---------------------------------------------------------------------------
# scrolled back
# ---------------------------------------------------------------------------

class _Prompt:
    """What `promptkeys` knows a prompt by, for its wheel and its drag to work
    on the rows above the box."""
    is_done = False

    @property
    def output(self):
        return self

    @property
    def loop(self):
        return self

    def write_raw(self, text: str) -> None:
        from aetheris import screen
        with screen.ledger.lock:
            _out().write(between(text))

    def flush(self) -> None:
        _out().flush()

    def invalidate(self) -> None:
        pass                              # the reader looks ten times a second

    def call_later(self, seconds: float, function, *arguments) -> None:
        def late():
            with _state:
                function(*arguments)
        timer = threading.Timer(seconds, late)
        timer.daemon = True
        timer.start()


_prompt = _Prompt()
_SEEN_MOUSE = re.compile(r"\x1b\[<\d+;\d+;\d+[Mm]")


def hold(text: str) -> bool:
    """Keep `text`, already on record, until the view is back at the bottom.
    False when it is there: write it. With `ledger.lock` held."""
    if _held is None:
        return False
    _held.append(text)
    return True


def _catch_up() -> None:
    """Rows were recorded since: the view stays on the ones it shows."""
    global _held_at, _unseen
    from aetheris import promptkeys, screen
    more, _held_at = screen.ledger.count - _held_at, screen.ledger.count
    _unseen += more
    for view in (promptkeys._view, promptkeys._drag):
        if view is not None:
            view.scroll += more


def _mouse(report: str) -> None:
    """The wheel, or a drag, over the rows above the box."""
    global _held, _held_at, _unseen
    import types
    from aetheris import promptkeys, screen
    with screen.ledger.lock:
        if _shown is None:
            return
        ledger = screen.ledger
        room = _shown[1] - _shown[2]
        if _held is None:
            above = min(room - 1, len(ledger.rows))
            promptkeys._prompts[_prompt] = {"peak": 0, "above": above, "last": above}
        point = promptkeys._vt_point(types.SimpleNamespace(data=report, app=_prompt))
        if point is None:
            return
        if point[0] == "paste":
            from aetheris import tui
            tui._pasted(screen.clipboard() or "")
            return
        if _held is None:
            if not (point[0] == "wheel" and point[3] > 0 or point[0] == "down"):
                return
            # From here the rows on screen are the last ones on record, whatever
            # a question or a menu left there; and nothing moves them.
            _held, _held_at, _unseen = [], ledger.count, 0
            ledger.on_change = None
            _out().write("\033[?25l" + _output(room) + "\0337" + _park())
        _catch_up()
        promptkeys.handle(_prompt, point)
        view = promptkeys._view
        if promptkeys._drag is None and (view is None or view.scroll <= _unseen):
            _to_the_bottom()


def _to_the_bottom() -> None:
    """The view back where the output goes on, and what was held back written."""
    global _held
    from aetheris import promptkeys, screen, sidebar
    with screen.ledger.lock:
        if _held is None:
            return
        _catch_up()
        if promptkeys._drag is not None:
            promptkeys.release(_prompt, copy=False)
        promptkeys._view = None
        if "⇡" in promptkeys._note[0]:
            promptkeys._note = ("", 0.0)      # so many rows up: no more
        above = promptkeys.rows_known(_prompt)
        text, _held = "".join(_held), None
        _prompt.write_raw(screen.frame(above, None, _unseen))
        if config.sidebar_shown():
            _prompt.write_raw(sidebar.paint())
            text = sidebar.around(text)
        _out().write(between(text))
        _out().flush()
        screen.ledger.on_change = promptkeys.rows_moved


# ---------------------------------------------------------------------------
# the keyboard
# ---------------------------------------------------------------------------

def _take_keyboard():
    """No echo and no line editing until the returned call; Ctrl+C still a signal.

    Ctrl+Z is not: a program stopped here would leave the shell with rows that
    do not scroll and no cursor. The prompt does not stop on it either."""
    if config.CURRENT_OS == "Windows":
        return _take_console()
    import termios
    fd = sys.stdin.fileno()
    before, quiet = termios.tcgetattr(fd), termios.tcgetattr(fd)
    # IEXTEN too: with it on, macOS keeps Ctrl+O (and stops on Ctrl+Y) itself.
    quiet[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
    quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
    quiet[6][termios.VSUSP] = bytes([os.fpathconf(fd, "PC_VDISABLE")])
    termios.tcsetattr(fd, termios.TCSANOW, quiet)
    return lambda: termios.tcsetattr(fd, termios.TCSADRAIN, before)


def _take_console():
    """The same on Windows, with keys coming as a terminal sends them: a paste
    marked, the mouse reported. As prompt_toolkit has the console at a prompt."""
    global _marked
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    console = ctypes.c_void_p(kernel32.GetStdHandle(-10))
    before = ctypes.c_ulong()
    if not kernel32.GetConsoleMode(console, ctypes.byref(before)):
        _marked = False
        return lambda: None
    quiet = before.value & ~0x0006                                  # ECHO_INPUT, LINE_INPUT
    _marked = bool(kernel32.SetConsoleMode(console, quiet | 0x0200))      # VIRTUAL_TERMINAL_INPUT
    if not _marked:
        kernel32.SetConsoleMode(console, quiet)
    return lambda: kernel32.SetConsoleMode(console, before.value)


def _console_text() -> str:
    """Windows: what was typed since the last look, without waiting.

    From the console's own records. `msvcrt.kbhit` looks at a key through the
    code page, where a Hangul syllable can be no key at all."""
    import ctypes
    from aetheris import tui
    try:
        from prompt_toolkit.win32_types import INPUT_RECORD
    except ImportError:
        return tui.console_keys()
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    console = ctypes.c_void_p(kernel32.GetStdHandle(-10))
    waiting, read, keys = ctypes.c_ulong(), ctypes.c_ulong(), ""
    while kernel32.GetNumberOfConsoleInputEvents(console, ctypes.byref(waiting)) and waiting.value:
        records = (INPUT_RECORD * waiting.value)()
        if not kernel32.ReadConsoleInputW(console, records, waiting.value, ctypes.byref(read)):
            break
        for record in records[:read.value]:
            key = record.Event.KeyEvent
            # A character typed by its number comes when Alt (0x12) is let go.
            if record.EventType == 1 and (key.KeyDown or key.VirtualKeyCode == 0x12) \
                    and key.uChar.UnicodeChar != "\0":
                keys += key.uChar.UnicodeChar
    return tui.whole_characters(keys)


def _keys(decoder, wait: float) -> str:
    """What was pressed, "" after `wait` seconds of nothing. Read with `_state`
    held and only while nothing is asked, so a question's keys stay its own."""
    if config.CURRENT_OS == "Windows":
        with _state:
            keys = "" if _asides or not _open else _console_text()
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
        for report in _SEEN_MOUSE.findall(text):
            _mouse(report)
        text = _SEEN_MOUSE.sub("", text)
        if text:
            _to_the_bottom()              # the person is typing again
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
    global _open, _asides, _held, _keyboard, _reader
    from aetheris import screen, tui
    try:
        if _open or not config.sidebar_capable() or not sys.stdin or not sys.stdin.isatty():
            return
        _keyboard = _take_keyboard()
    except Exception:
        return                            # no terminal to read is not a failure
    # A Ctrl+C in the middle of `aside` may have left its count behind.
    _open, _asides, _held, tui._pasting = True, 0, None, None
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
