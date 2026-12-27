"""What is on the screen, row by row - so a drag can select part of it.

A terminal selects cells, and knows nothing of what they are: a drag down a
block of reasoning takes the `│` in front of every row with it, and one that
runs past the end of an answer takes the tool call under it. The terminal
cannot be told otherwise, so while the prompt is open the mouse is taken from
it (`MOUSE_SELECT`) and the selecting is done here, where it is known which
rows are a thought, which are an answer, and where on each row the text
starts.

Three parts:

- **The ledger** (`Ledger`). Everything the program prints passes through a
  `Recorder` on `sys.stdout`, and is kept as the screen rows it became -
  wrapped where the terminal wraps, with the colour it was printed in. The
  code that prints a thought or an answer says so (`block`), and each row
  remembers.
- **The selection** (`Ledger.select`, `Ledger.text`). A drag is two points; the
  selection is the cells between them, kept inside the block it started in
  and inside the part of each row that is text.
- **The clipboard** (`copy`). The platform's own tool where there is one, and
  OSC 52 as well, which is what reaches the clipboard through SSH.

Nothing here reads the terminal. The ledger is this program's own account of
what it printed, and `frame` paints the rows above the prompt from that
account before anything is highlighted - so what is selected is always what
is shown, even where the account and the screen had drifted apart.
"""
import base64
import collections
import contextlib
import io
import os
import re
import subprocess
import sys
import threading

from aetheris import config
from aetheris import paths

# How far back a drag can scroll. A drag starts on a row on screen, but the
# wheel - or holding it at the top edge - carries it up through what was
# printed before, which is drawn from here; a long answer is a few hundred rows.
ROWS_KEPT = 5000

# What the program writes that is not text: colour (`m`), erasing the line
# (`K`) or the screen (`J`), and - with the screen - going home (`H`).
_TOKEN = re.compile(r"(\033\[[0-9;?]*[A-Za-z]|\033\][^\a\033]*(?:\a|\033\\)|\r|\n|\t|\a)")
_PARTIAL = re.compile(r"\033(?:\[[0-9;?]*)?$")
_ESCAPE = re.compile(r"\033\[[0-9;?]*[A-Za-z]")

# Where a row's text starts when it is drawn in a gutter, and the rows that are
# only the box around something.
_GUTTER = re.compile(r"^\s*[│┃❯$] ")
_FRAME = re.compile(r"^\s*(?:[╭╰]─|[─━]{4,}\s*$)")
_BLANK = re.compile(r"^\s*(?:[│┃]\s*)?$")
_INDENT = 2                   # the margin everything else is printed behind

REVERSE, PLAIN = "\033[7m", "\033[27m"
OSC52_LIMIT = 100_000         # bytes of text; terminals refuse far less than this


class Row:
    """One row of the screen: what was written on it, and what it is part of."""

    __slots__ = ("raw", "kind", "soft", "glue", "ref")

    def __init__(self, raw: str, kind: str, soft: bool, glue, ref=None):
        self.raw = raw            # the row as printed, colour included
        self.kind = kind          # "thinking", "answer", or "" for everything else
        self.soft = soft          # the terminal wrapped the row before into this one
        self.glue = glue          # what joins it to the row before; None is a new line
        self.ref = ref            # the transcript entry it shows cut (`tag`), or None

    @property
    def plain(self) -> str:
        return _ESCAPE.sub("", self.raw)

    @property
    def blank(self) -> bool:
        """An empty line of a block: nothing on it, or only its gutter."""
        return not self.soft and _BLANK.match(self.plain) is not None

    def bounds(self, wrapped: bool = False) -> tuple:
        """The cells of this row that are text: (first, one past the last).

        `wrapped` is a row the terminal carried over into the next: it runs to
        its last cell, and a space there is the one between two words.
        """
        full = self.plain
        plain = full if wrapped else full.rstrip()
        if not plain.strip() or _FRAME.match(plain):
            return 0, 0
        # Matched before the strip as well: an empty line of a thought is
        # `  │ `, and stripped to `  │` it no longer looked like a gutter - so
        # the `│` itself was taken as the text and a drag copied the rail.
        gutter = None if self.soft else (_GUTTER.match(plain) or _GUTTER.match(full))
        if gutter:
            if plain.endswith(" │"):          # the far wall of a code frame
                plain = plain[:-2].rstrip()
            return _cells(gutter.group(0)), max(_cells(gutter.group(0)), _cells(plain))
        first = 0 if self.soft else min(_INDENT, len(plain) - len(plain.lstrip(" ")))
        return first, _cells(plain)


def _cells(text: str) -> int:
    return sum(config.cell_width(char) for char in text)


class Ledger:
    """The rows this program has printed, newest last."""

    def __init__(self):
        self.rows: collections.deque = collections.deque(maxlen=ROWS_KEPT)
        self.kind = ""            # what is being printed now, as `block` set it
        self.glue = None
        self.lock = threading.RLock()
        self.on_change = None     # called before the rows move, with the lock held
        self._raw = ""            # the row being written
        self._used = 0            # cells of it
        self._soft = False
        self._sgr = ""            # the colour in force
        self._opened = ""         # ... as it was when this row began
        self._pending = ""        # an escape cut in two by the end of a write
        self._before_cr = None    # the row as it was before a bare CR, for CR LF
        self.count = 0            # rows ever ended: a place that survives `maxlen`
        self._out = None          # what `feed` is collecting for the terminal

    # -- writing ------------------------------------------------------------

    def feed(self, text: str, out: list | None = None) -> None:
        """Account for `text` having been written to the terminal.

        With `out`, also collect what to send the terminal so that it wraps
        where the ledger does - at `tw`, which is narrower than the terminal
        while the sidebar is shown - and so that erasing a line stops there.
        """
        if not text:
            return
        with self.lock:
            self._out = out
            text = self._pending + text
            cut = _PARTIAL.search(text)
            self._pending = text[cut.start():] if cut else ""
            if cut:
                text = text[:cut.start()]
            width = max(1, config.tw())
            try:
                for piece in _TOKEN.split(text):
                    if not piece:
                        continue
                    before_cr, self._before_cr = self._before_cr, None
                    if piece == "\n":
                        if before_cr is not None:
                            # CR LF - a Windows command's line end: the cursor went
                            # back, nothing was drawn over, and the row stays.
                            self._raw, self._used, self._opened = before_cr
                        self._emit(piece)
                        self._end_row()
                        self._soft = False
                    elif piece == "\r":
                        # Back to the margin to draw over the row: a spinner frame,
                        # a line about to be erased. What was there is gone -
                        # unless a newline comes next (above).
                        self._emit(piece)
                        self._before_cr = (self._raw, self._used, self._opened)
                        self._raw, self._used, self._opened = "", 0, self._sgr
                    elif piece == "\t":
                        self._write(" " * (8 - self._used % 8), width)
                    elif piece == "\a":
                        # Rung, not kept: a row is drawn again on every scroll.
                        self._emit(piece)
                    elif piece[0] == "\033":
                        self._emit(self._bounded(piece, width))
                        self._escape(piece)
                    else:
                        self._write(piece, width)
            finally:
                self._out = None

    def _emit(self, text: str) -> None:
        if self._out is not None and text:
            self._out.append(text)

    def _bounded(self, piece: str, width: int) -> str:
        """`piece`, with an erase to the end of the line stopped at `width`.

        Only asked while `out` is collected, that is while something sits to
        the right of `width` that the line's own erase must not take with it.
        ECH erases cells from the cursor without moving it.
        """
        if piece in ("\033[K", "\033[0K"):
            room = width - self._used
            return f"\033[{room}X" if room > 0 else ""
        if piece == "\033[2K":
            return f"\0337\r\033[{width}X\0338"
        return piece

    def _write(self, text: str, width: int) -> None:
        for char in text:
            cells = config.cell_width(char)
            if self._used + cells > width:
                # Where the terminal wraps, and what it wraps into: a row that
                # starts at the margin with nothing in front of it. Said to the
                # terminal too when it is wider than `width`.
                self._emit("\r\n")
                self._end_row()
                self._soft = True
            self._emit(char)
            self._raw += char
            self._used += cells

    def _escape(self, piece: str) -> None:
        final = piece[-1]
        if piece[1] != "[":
            return                            # a title, a hyperlink: nothing drawn
        if final == "m":
            self._sgr = "" if piece in ("\033[m", "\033[0m") else (self._sgr + piece)[-240:]
            self._raw += piece
        elif final == "K":
            if self._used == 0 or piece == "\033[2K":
                self._raw, self._used = "", 0
        elif final == "J" and piece in ("\033[2J", "\033[3J"):
            if self.on_change:
                self.on_change()
            self.rows.clear()
            self._raw, self._used, self._soft = "", 0, False

    def _end_row(self) -> None:
        if self.on_change:
            self.on_change()
        glue = None if self._soft else self.glue
        self.rows.append(Row(self._opened + self._raw, self.kind, self._soft, glue))
        self.count += 1
        self._raw, self._used, self._opened = "", 0, self._sgr

    # -- reading ------------------------------------------------------------

    def block(self, index: int) -> tuple:
        """The first and last row of the block row `index` is in."""
        kind = self.rows[index].kind
        first = last = index
        while first > 0 and self.rows[first - 1].kind == kind:
            first -= 1
        while last + 1 < len(self.rows) and self.rows[last + 1].kind == kind:
            last += 1
        return first, last

    def select(self, anchor: tuple, head: tuple) -> dict:
        """The cells between two (row, column) points: {row: (first, past)}.

        Kept to the block the drag began in, and on each row to the part that
        is text - so a drag that leaves a thought stops at its last word, and
        one that crosses the gutter does not take the gutter.
        """
        with self.lock:
            if not 0 <= anchor[0] < len(self.rows):
                return {}
            first, last = self.block(anchor[0])
            if head[0] < first:
                head = (first, 0)
            elif head[0] > last:
                head = (last, sys.maxsize)
            (top, left), (bottom, right) = sorted((anchor, head))
            chosen = {}
            for index in range(top, bottom + 1):
                lo, hi = self.rows[index].bounds(
                    index + 1 < len(self.rows) and self.rows[index + 1].soft)
                start = max(lo, self._snap(index, left)) if index == top else lo
                end = min(hi, self._snap(index, right, after=True)) if index == bottom else hi
                if end > start:
                    chosen[index] = (start, end)
                elif top < index < bottom and self.rows[index].blank:
                    # Kept as an empty span, so the copy keeps the empty line
                    # between two paragraphs instead of closing them up.
                    chosen[index] = (hi, hi)
            return chosen

    def _snap(self, index: int, column: int, after: bool = False) -> int:
        """`column` moved to the edge of the character it falls in.

        A wide character is two cells and cannot be half selected: a drag
        that starts or ends in the middle of one takes all of it.
        """
        at = 0
        for char in self.rows[index].plain:
            cells = config.cell_width(char)
            if at <= column < at + cells:
                return at + cells if after else at
            at += cells
        return column + 1 if after else column

    def text(self, chosen: dict) -> str:
        """What `chosen` says, as it was before it was laid out in rows."""
        with self.lock:
            out = ""
            for count, index in enumerate(sorted(chosen)):
                row = self.rows[index]
                if count:
                    # A row the terminal wrapped is the same line going on; one
                    # the program wrapped says what it broke on. Rows skipped
                    # between two chosen ones were frames, and end the line.
                    whole = index - 1 in chosen
                    out += ("" if row.soft and whole else
                            row.glue if row.glue is not None and whole else "\n")
                out += _slice(row.plain, *chosen[index])
            return out

    def paint(self, index: int, span=None) -> str:
        """Row `index` as it is drawn, with `span` of it in reverse video."""
        raw = self.rows[index].raw
        return _relight(raw, *span) if span else raw


def _relight(raw: str, lo: int, hi: int) -> str:
    """`raw` with cells `lo` to `hi` in reverse video.

    A colour change inside the span is followed by the reverse again: a reset
    there would end the highlight along with everything else.
    """
    out, at, lit = "", 0, False
    for piece in re.split(f"({_ESCAPE.pattern})", raw):
        if not piece:
            continue
        if _ESCAPE.fullmatch(piece):
            out += piece + (REVERSE if lit else "")
            continue
        for char in piece:
            if lit and at >= hi:
                out, lit = out + PLAIN, False
            if not lit and lo <= at < hi:
                out, lit = out + REVERSE, True
            out += char
            at += config.cell_width(char)
    return out + (PLAIN if lit else "")


def _slice(plain: str, lo: int, hi: int) -> str:
    out, at = "", 0
    for char in plain:
        if lo <= at < hi:
            out += char
        at += config.cell_width(char)
    return out


ledger = Ledger()


@contextlib.contextmanager
def block(kind: str, glue=None):
    """Say what is being printed, for as long as it is being printed.

    `glue` is for a row the program cut out of a longer line itself: what the
    cut took - a space, or nothing - and so what puts the line back together.
    """
    before = ledger.kind, ledger.glue
    ledger.kind, ledger.glue = kind, glue
    try:
        yield
    finally:
        ledger.kind, ledger.glue = before


def typed(prompt: str, answer: str = "") -> None:
    """Account for a line the terminal echoed rather than the program printed.

    `input()` and the prompt write straight to the terminal, past the recorder,
    and what they leave behind is a row like any other.
    """
    ledger.feed(f"{prompt}{answer}\033[0m\n")


def snapshot() -> list:
    """The rows on record now, to be put back with `restore`."""
    with ledger.lock:
        return list(ledger.rows)


def restore(rows: list, out) -> None:
    """Clear the screen and draw `rows` from the top, exactly as they were.

    Not printed again through the code that first printed them: the rows are
    what the terminal showed, colour, wrapping and all, so drawing them back is
    the screen as it was - which re-rendering from a record of the turn never
    quite is. The ledger becomes them too, kinds and all, so a drag over them
    selects what it did before.
    """
    from aetheris import typebox
    typebox._to_the_bottom()
    with ledger.lock:
        if ledger.on_change:
            ledger.on_change()
        ledger.rows.clear()
        ledger.rows.extend(rows)
        ledger._raw, ledger._used, ledger._soft = "", 0, False
        ledger._pending = ""
        ledger._before_cr = None
    with ledger.lock:
        out.write(typebox.between("\033[2J\033[3J\033[H\033[0m"
                                  + "".join(row.raw + "\033[0m\n" for row in rows)))
        out.flush()
        _box_again("\033[2J")


def tag(start: int, ref: tuple, count: int | None = None) -> None:
    """Mark the rows printed from `start` (a `written` mark) on - `count` of
    them, or all since - as showing the transcript entry `ref` cut short: what
    Ctrl+O swaps for the whole of it. Rows no longer on record are passed over."""
    with ledger.lock:
        first = len(ledger.rows) - (ledger.count - start)
        last = len(ledger.rows) if count is None else min(first + count, len(ledger.rows))
        for index in range(max(first, 0), last):
            ledger.rows[index].ref = ref


def rows_of(draw) -> list:
    """The rows `draw()` prints, laid out as the screen would, without
    printing them or touching the ledger: for a drawing put in place later."""
    global ledger
    kept, real = ledger, sys.stdout
    ledger = Ledger()
    sys.stdout = Recorder(io.StringIO())
    try:
        draw()
        return list(ledger.rows)
    finally:
        ledger, sys.stdout = kept, real


def written() -> int:
    """Rows printed so far: mark a place with it, for `replace` to find."""
    return ledger.count


def replace(start: int, count: int, rows: list, out) -> bool:
    """Put `rows` where the `count` rows printed from `start` on are, and redraw.

    For a block already printed and since followed by more: a thought folded
    to one line, or opened again, in the middle of a reply. False when those
    rows are no longer on record - the screen was cleared since.
    """
    with ledger.lock:
        current = list(ledger.rows)
        at = len(current) - (ledger.count - start)
        if at < 0 or at + count > len(current):
            return False
        ledger.count += len(rows) - count
    restore(current[:at] + list(rows) + current[at + count:], out)
    return True


def frame(rows_above: int, chosen: dict | None = None, scroll: int = 0) -> str:
    """Draw the rows above the prompt from the ledger, `chosen` highlighted.

    The whole stretch, not just the rows that changed: it is what makes the
    screen agree with the ledger before a selection is drawn over it. The
    cursor and its colour are saved around it, so the prompt underneath never
    learns that anything was written.

    `scroll` rows back, the stretch ends that far before the last row: what a
    drag sees once the wheel has carried it up. 0 is the screen as it is.
    """
    with ledger.lock:
        end = max(len(ledger.rows) - max(scroll, 0), 0)
        count = min(rows_above, end)
        start = end - count
        out = ["\0337"]
        for offset in range(count):
            index = start + offset
            out.append(f"\033[{rows_above - count + offset + 1};1H\033[0m\033[2K"
                       + ledger.paint(index, (chosen or {}).get(index)) + "\033[0m")
        out.append("\0338")
        return "".join(out)


# ---------------------------------------------------------------------------
# the recorder
# ---------------------------------------------------------------------------

def _box_again(text: str) -> None:
    """Draw the typing box again after what erased the screen, the box with it."""
    from aetheris import typebox
    if typebox.shown() and "J" in text and _ERASES.search(text) and typebox._held is None:
        sys.__stdout__.write(typebox.paint())
        sys.__stdout__.flush()


_ERASES = re.compile(r"\033\[[0-3]?J")


class Recorder:
    """`sys.stdout`, with everything written through it noted in the ledger."""

    def __init__(self, target):
        self.target = target

    def write(self, text):
        text = text if isinstance(text, str) else str(text)
        if config.sidebar_shown():
            return self._beside_sidebar(text)
        if "\n" in text:
            self._off_sidebar()
        # The lock is what the sidebar and the typing box draw under: nothing of
        # theirs lands in the middle of this.
        with ledger.lock:
            try:
                ledger.feed(text)
            except Exception:
                pass              # the account is a convenience; printing is not
            from aetheris import typebox
            if not typebox.hold(text):
                self.target.write(typebox.between(text))
                _box_again(text)
        return len(text)

    def _off_sidebar(self):
        """A panel the terminal is now too small for, erased before a newline.

        Left to the panel's own second-by-second look, the rows that scrolled
        off in the meantime took it into the scrollback.
        """
        from aetheris import sidebar, typebox
        if not sidebar._drawn or sidebar._prompt_open():
            return
        with ledger.lock:
            self.target.write(typebox.between(sidebar.withdraw()))

    def _beside_sidebar(self, text):
        """`text` wrapped where the ledger wraps it, and the panel kept whole."""
        from aetheris import sidebar
        with ledger.lock:
            out = []
            try:
                ledger.feed(text, out)
                shown = "".join(out)
            except Exception:
                shown = text      # printed as it was, if not where it belongs
            from aetheris import typebox
            if not typebox.hold(shown):
                self.target.write(typebox.between(sidebar.around(shown)))
                _box_again(text)
        return len(text)

    def flush(self):
        return self.target.flush()

    def fileno(self):
        return self.target.fileno()

    def __getattr__(self, name):
        return getattr(self.target, name)


def _layers(stream):
    while stream is not None:
        yield stream
        stream = getattr(stream, "__dict__", {}).get("target")


def install() -> None:
    """Put a recorder on `sys.stdout` unless one is there.

    Called at the top of every prompt as well as at start, for the reason the
    remote's mirror is: `patch_stdout` swaps `sys.stdout` for a proxy of its
    own while a prompt is open, and what is printed above the prompt goes
    through that.
    """
    if not any(isinstance(layer, Recorder) for layer in _layers(sys.stdout)):
        sys.stdout = Recorder(sys.stdout)


def recording() -> bool:
    """Whether what is printed now is on record, so it can be drawn again in place."""
    return any(isinstance(layer, Recorder) for layer in _layers(sys.stdout))


def terminal():
    """What the recorder writes to, wherever in `sys.stdout` the recorder is."""
    return next((beneath(layer) for layer in _layers(sys.stdout) if isinstance(layer, Recorder)),
                sys.stdout)


def beneath(stream):
    """`stream` without the recorder: where the prompt itself draws.

    What prompt_toolkit writes is cursor movement around its own rows, not
    lines of the transcript; what it leaves behind is accounted for with
    `typed` once it is done.
    """
    while isinstance(stream, Recorder):
        stream = stream.target
    return stream


# ---------------------------------------------------------------------------
# the clipboard
# ---------------------------------------------------------------------------

# Where WSL finds Windows' own programs when PATH does not say. A distro with
# `appendWindowsPath = false`, or a shell started by a multiplexer without the
# Windows half of PATH, has no `clip.exe` to find - and then nothing could
# reach the clipboard at all, while the note beside the prompt said "copied".
WINDOWS_SYSTEM32 = "/mnt/c/Windows/System32"


def _on_wsl() -> bool:
    return (sys.platform.startswith("linux")
            and (os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop")
                 or "microsoft" in os.uname().release.lower()))


def _windows_program(name: str, *folders: str) -> str:
    """A Windows program by name: from PATH, else where Windows keeps it. "" if neither."""
    found = paths.which(name)
    if found or not _on_wsl():
        return found or ""
    path = os.path.join(WINDOWS_SYSTEM32, *folders, name)
    return path if os.path.isfile(path) else ""


def _tools() -> list:
    """The commands that take text for the clipboard here: (argv, encoding)."""
    if sys.platform == "win32":
        return [(["clip"], "utf-16le")]
    if sys.platform == "darwin":
        return [(["pbcopy"], "utf-8")]
    found = []
    clip = _windows_program("clip.exe")
    if clip:
        # WSL: the Windows clipboard, asked directly rather than through an
        # X server that may or may not be passing its own along.
        found.append(([clip], "utf-16le"))
    if os.environ.get("WAYLAND_DISPLAY") and paths.which("wl-copy"):
        found.append((["wl-copy"], "utf-8"))
    if os.environ.get("DISPLAY"):
        if paths.which("xclip"):
            found.append((["xclip", "-selection", "clipboard"], "utf-8"))
        if paths.which("xsel"):
            found.append((["xsel", "--clipboard", "--input"], "utf-8"))
    return found


_ASK_WINDOWS = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                "Get-Clipboard -Raw")


def _readers() -> list:
    """The commands that print what the clipboard holds, as UTF-8."""
    powershell = (paths.which("powershell.exe") or paths.which("powershell")
                  or _windows_program("powershell.exe", "WindowsPowerShell", "v1.0"))
    asked = [[powershell, "-NoProfile", "-NonInteractive", "-Command", _ASK_WINDOWS]]
    if sys.platform == "win32":
        return asked if powershell else []
    if sys.platform == "darwin":
        return [["pbpaste"]]
    found = asked if powershell else []       # WSL, again
    if os.environ.get("WAYLAND_DISPLAY") and paths.which("wl-paste"):
        found.append(["wl-paste", "--no-newline"])
    if os.environ.get("DISPLAY"):
        if paths.which("xclip"):
            found.append(["xclip", "-selection", "clipboard", "-o"])
        if paths.which("xsel"):
            found.append(["xsel", "--clipboard", "--output"])
    return found


def clipboard() -> str:
    """What is on the clipboard, as text. "" when nothing here can read it.

    A terminal pastes on a right click, and stops when a program takes the
    mouse - the click is reported instead. So the program does the pasting.
    """
    for argv in _readers():
        try:
            done = subprocess.run(argv, timeout=5, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return done.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    return ""


SCREEN_CHUNK = 76            # GNU screen's passthrough holds 768 bytes at a time


def osc52(text: str) -> str:
    """The escape that asks the terminal itself to take `text`. "" if too long.

    Inside GNU screen (`STY`) the escape stops at screen, which keeps it for
    itself, so it is passed through to the terminal outside in DCS strings
    short enough for screen to hold.
    """
    data = text.encode("utf-8")
    if len(data) > OSC52_LIMIT:
        return ""
    encoded = base64.b64encode(data).decode("ascii")
    if os.environ.get("STY") and not os.environ.get("TMUX"):
        chunks = [encoded[i:i + SCREEN_CHUNK] for i in range(0, len(encoded), SCREEN_CHUNK)]
        return "\033P\033]52;c;" + "\033\\\033P".join(chunks) + "\a\033\\"
    return f"\033]52;c;{encoded}\a"


def copy(text: str) -> bool:
    """Put `text` on the clipboard with the platform's own tool. False if none did.

    The caller sends `osc52` as well: over SSH the tools here would fill the
    clipboard of the wrong machine, and the terminal is the one thing that is
    always on the right one.
    """
    for argv, encoding in _tools():
        try:
            done = subprocess.run(argv, input=text.encode(encoding), timeout=3,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False
