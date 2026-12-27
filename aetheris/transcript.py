"""The conversation as it really was, for Ctrl+O.

What is printed during a turn is cut to fit: an argument to 120 characters, a
tool result to 600, and a model's thinking not at all unless `SHOW_THINKING`
is on. That is right while it scrolls past and wrong the moment the cut part
is the part that matters - the command that failed, the file that was written,
the reasoning behind a strange call. The conversation history does not have it
either: thinking is never kept there, and compression rewrites the rest.

So each turn is recorded here as it happens, whole, and Ctrl+O at the prompt
is a toggle. The rows a cut entry was drawn on name it (`screen.tag`), and
expanding swaps just those rows for the entry in full (`expand`), leaving the
rest of the screen as it was; pressed again it puts the screen back the way it
was before (`app._toggle_transcript`, from the rows `screen` kept). Drawing the
whole conversation (`show`) is for a screen with nothing marked, and for
when there is no screen to put back.

Every turn of this conversation, not only the last: `/clear` starts the
record again (`reset`). It is saved with the session (`export`), so a session
loaded later has its thinking and tool output to show (`restore`). It is held to `MAX_CHARS`,
oldest turns first, so a long session that wrote large files is not holding
all of them twice for ever.
"""
import contextlib

from aetheris import config
from aetheris.config import S

MAX_CHARS = 4_000_000

# [{"prompt": str, "entries": [(kind, name, body), ...]}], oldest first.
_turns: list = []
# What a slash command printed - `/help`, a listing - which no message holds:
# [{"at": len(messages) then, "turn": turns recorded then, dropped ones
# included, "line": str, "text": str}]. A redraw draws the conversation from
# its messages and a resume from these turns; either puts these back between.
_asides: list = []
ASIDES_KEPT = 30
ASIDE_CHARS = 8_000
_dropped = 0                 # turns let go of to stay under MAX_CHARS
_paused = 0                  # > 0 while a redraw prints through the recorders
expanded = False             # what Ctrl+O last drew


def reset() -> None:
    """A new conversation: nothing of the last one is what Ctrl+O is about."""
    global _dropped, expanded
    _turns.clear()
    _asides.clear()
    _dropped = 0
    expanded = False


def aside(at: int, line: str, text: str) -> None:
    """Keep what the command `line` printed, after the first `at` messages."""
    if _paused or not text.strip():
        return
    if len(text) > ASIDE_CHARS:
        text = text[:ASIDE_CHARS] + "\n  …\n"
    _asides.append({"at": int(at), "turn": _dropped + len(_turns), "line": str(line),
                    "text": str(text)})
    del _asides[:-ASIDES_KEPT]


def asides() -> list:
    return [dict(a) for a in _asides]


def clamp_asides(count: int) -> None:
    """The conversation is `count` messages now: one shortened by /compact or
    /rewind keeps its asides at its end, not where later messages will land."""
    for aside in _asides:
        aside["at"] = min(aside["at"], count)


def start(prompt: str = "") -> None:
    """A new turn, begun by `prompt` - the line as it was typed."""
    global expanded
    if _paused:
        return
    _turns.append({"prompt": str(prompt or ""), "entries": []})
    # What is on screen is collapsed again from here on: the turn about to
    # scroll past is drawn the ordinary way.
    expanded = False
    _trim()


@contextlib.contextmanager
def paused():
    """Print through the formatters without recording what they print.

    A redraw - Ctrl+O, a resized window - draws the conversation with the same
    functions that record it live, and recording it again was how one turn
    came to be shown twice, or a cleared conversation came back.
    """
    global _paused
    _paused += 1
    try:
        yield
    finally:
        _paused -= 1


def _add(kind: str, name: str, body) -> "tuple | None":
    """Record an entry. Returns where it is - (turn, index), the turn counted
    from the first ever, dropped ones included - for the screen's rows that
    show it (`screen.tag`); None while paused."""
    if _paused:
        return None
    if not _turns:
        _turns.append({"prompt": "", "entries": []})
    _turns[-1]["entries"].append((kind, name, body))
    return _dropped + len(_turns) - 1, len(_turns[-1]["entries"]) - 1


def thought(text: str, seconds: float = 0.0) -> "tuple | None":
    """Reasoning, whole. Its name is how long it took, in seconds, or ""."""
    if text.strip():
        return _add("thinking", f"{seconds:.1f}" if seconds else "", text.strip("\n"))
    return None


def _took(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    return f"{int(seconds // 60)}m {int(seconds % 60)}s"


def thought_note(seconds: float = 0.0, lines: int = 0) -> str:
    """The line left where hidden reasoning was: how long, and how to see it."""
    if seconds:
        what = f"thought for {_took(seconds)}"
    else:
        what = f"thought - {lines} line{'s' if lines != 1 else ''}"
    return f"  {S.GRAY}✻ {what} · Ctrl+O shows it{S.R}"


def said(text: str) -> None:
    if text.strip():
        _add("answer", "", text.strip("\n"))


def call(name: str, arguments: dict) -> "tuple | None":
    return _add("call", name, dict(arguments or {}))


def result(name: str, text: str) -> "tuple | None":
    return _add("result", name, str(text))


def shell(command: str, output: str) -> "tuple | None":
    """A `!command` the person ran: its own turn, with what it printed."""
    start(f"!{command}")
    return _add("shell", command, str(output))


def is_cut(kind: str, name: str, body) -> bool:
    """Whether the ordinary drawing of this entry leaves part of it out - the
    same tests `tui`'s formatters make. Only such an entry has a fuller form
    for Ctrl+O to show."""
    from aetheris import tui
    if kind == "thinking":
        return not config.SHOW_THINKING
    if kind == "call":
        return any((name in tui._DIFFED and key in tui._DIFFED_KEYS) or len(str(value)) > 120
                   for key, value in dict(body or {}).items())
    if kind == "result":
        return len(str(body)) > 600
    if kind == "shell":
        lines = str(body).rstrip("\n").split("\n")
        return (len(lines) > tui.SHELL_LINES
                or len("\n".join(lines[:tui.SHELL_LINES])) > tui.SHELL_LINES * 400)
    return False


def _size(turn: dict) -> int:
    total = len(turn["prompt"])
    for _kind, _name, body in turn["entries"]:
        total += sum(len(str(v)) for v in body.values()) if isinstance(body, dict) \
            else len(str(body))
    return total


def _trim() -> None:
    global _dropped
    total = sum(_size(turn) for turn in _turns)
    while len(_turns) > 1 and total > MAX_CHARS:
        total -= _size(_turns.pop(0))
        _dropped += 1


def entries() -> list:
    """The last turn's entries - what the turn that just ran did."""
    return list(_turns[-1]["entries"]) if _turns else []


def dropped() -> int:
    """How many of the oldest turns the record no longer has."""
    return _dropped


def turns() -> list:
    return [{"prompt": t["prompt"], "entries": list(t["entries"])} for t in _turns]


# What a session file keeps of the record, at most. The newest turns are kept;
# a session that wrote whole large files is not rewritten at that size on
# every save.
SAVED_CHARS = 1_000_000


def export() -> dict:
    """The record, for the session file: {"turns": [...], "dropped": n}."""
    import json
    kept, total = [], 0
    for turn in reversed(_turns):
        total += _size(turn)
        if kept and total > SAVED_CHARS:
            break
        kept.append(turn)
    kept.reverse()
    # Through JSON and back, so an argument that is not plain data is a string
    # here rather than a session that cannot be written.
    turns = json.loads(json.dumps(kept, default=str))
    record = {"turns": turns, "dropped": _dropped + len(_turns) - len(kept)}
    if _asides:
        record["asides"] = asides()
    return record


def restore(saved) -> bool:
    """Make a session file's record this one. False if there was none to use."""
    global _dropped, expanded
    if not isinstance(saved, dict):
        return False
    _asides[:] = [{"at": a["at"], "turn": a["turn"] if isinstance(a.get("turn"), int) else 1 << 30,
                   "line": str(a.get("line") or ""), "text": a["text"]}
                  for a in saved.get("asides") or []
                  if isinstance(a, dict) and isinstance(a.get("at"), int)
                  and isinstance(a.get("text"), str)][-ASIDES_KEPT:]
    if not isinstance(saved.get("turns"), list):
        return False
    turns = []
    for turn in saved["turns"]:
        if not isinstance(turn, dict):
            continue
        entries = []
        for entry in turn.get("entries") or []:
            if isinstance(entry, (list, tuple)) and len(entry) == 3 \
                    and entry[0] in ("thinking", "answer", "call", "result", "shell"):
                kind, name, body = entry
                if kind == "call" and not isinstance(body, dict):
                    continue
                entries.append((kind, str(name or ""), body if kind == "call" else str(body)))
        turns.append({"prompt": str(turn.get("prompt") or ""), "entries": entries})
    if not turns:
        return False
    _turns[:] = turns
    try:
        _dropped = max(int(saved.get("dropped") or 0), 0)
    except (TypeError, ValueError):
        _dropped = 0
    expanded = False
    return True


def toggle() -> bool:
    """Flip between expanded and collapsed. Returns the new state."""
    global expanded
    expanded = not expanded
    return expanded


# ---------------------------------------------------------------------------
# drawing it
# ---------------------------------------------------------------------------

def show(full: bool | None = None) -> None:
    """Draw every recorded turn - in full, or as it scrolled past."""
    from aetheris import screen
    full = expanded if full is None else full
    if not _turns:
        print(f"\n  {S.GRAY}Ctrl+O: nothing to show yet - once there is a turn "
              f"it switches between everything in full and the usual view.{S.R}\n")
        return
    if full:
        print(f"  {S.PURPLE}◆ expanded - every thought and tool output in full"
              f"{S.R}  {S.GRAY}Ctrl+O collapses it{S.R}\n")
    if _dropped:
        print(f"  {S.MUTED}… {_dropped} earlier turn{'s' if _dropped != 1 else ''} "
              f"not kept{S.R}\n")
    waiting = sorted(_asides, key=lambda a: a["turn"])
    with paused():
        for index, turn in enumerate(_turns, _dropped):
            while waiting and waiting[0]["turn"] <= index:
                _draw_aside(waiting.pop(0))
            if turn["prompt"]:
                with screen.block(""):
                    print(f"  {S.USER_CLR}{S.BOLD}❯{S.R} {turn['prompt']}")
            for at, (kind, name, body) in enumerate(turn["entries"]):
                _draw(kind, name, body, full, (index, at))
            print()
        for aside in waiting:
            _draw_aside(aside)
    if not full:
        print(f"  {S.GRAY}Ctrl+O expands every thought and tool output{S.R}\n")


def full_rows(ref: tuple) -> "list | None":
    """Entry `ref` drawn whole, as screen rows that still name it; None when
    it is no longer on record. A `!command`'s `$ command` line is left out: on
    screen it sits above the rows being replaced, not among them.

    A hook's note is no part of a turn: its ref is ("note", (who, text))."""
    from aetheris import screen, tui
    turn, at = ref
    if turn == "note":
        rows = screen.rows_of(lambda: tui.show_hook_note(*at, full=True))
        for row in rows:
            row.ref = ref
        return rows
    index = turn - _dropped
    if not 0 <= index < len(_turns) or not 0 <= at < len(_turns[index]["entries"]):
        return None
    kind, name, body = _turns[index]["entries"][at]

    def draw():
        with paused():
            _draw("result" if kind == "shell" else kind, name, body, True)
    rows = screen.rows_of(draw)
    for row in rows:
        row.ref = ref
    return rows


def expand(rows: list) -> "list | None":
    """`rows` with every run of rows showing a cut entry swapped for the whole
    entry, and every other row as it is. None when no row shows one."""
    out, found, i = [], False, 0
    while i < len(rows):
        ref = rows[i].ref
        if ref is None:
            out.append(rows[i])
            i += 1
            continue
        j = i
        while j < len(rows) and rows[j].ref == ref:
            j += 1
        found = True
        whole = full_rows(ref)
        out.extend(rows[i:j] if whole is None else whole)
        i = j
    return out if found else None


def _draw_aside(aside: dict) -> None:
    import sys
    print(f"  {S.USER_CLR}{S.BOLD}❯{S.R} {aside['line']}")
    sys.stdout.write(aside["text"])


def _draw(kind: str, name: str, body, full: bool, ref=None) -> None:
    """One entry, in full or as it scrolled past. `ref` is where it is in the
    record, so the rows of a cut drawing can be found by Ctrl+O."""
    from aetheris import screen
    from aetheris.renderer import _render_full
    from aetheris import tui
    width = max(20, config.tw() - 6)
    if kind == "thinking":
        if not (full or config.SHOW_THINKING):
            try:
                seconds = float(name or 0)
            except ValueError:
                seconds = 0.0
            mark = screen.written()
            print(thought_note(seconds, body.count("\n") + 1))
            if ref:
                screen.tag(mark, ref)
            return
        print(f"\n  {S.MUTED}╭─ thinking{S.R}")
        took: list = []
        with screen.block("thinking"):
            for line in body.split("\n"):
                took.clear()
                rows = config.wrap_cells(line, width - 2, by_word=True, joins=took)
                for index, row in enumerate(rows):
                    with screen.block("thinking", took[index - 1] if index else None):
                        print(f"  {S.MUTED}│ {row}{S.R}")
        print(f"  {S.MUTED}╰─{S.R}")
    elif kind == "answer":
        if full:
            print()       # off the box above it, which live has no box to need
        with screen.block("answer"):
            print(_render_full(body))
    elif kind == "call":
        if not full:
            tui._fmt_tool_call(name, body, ref)
            return
        print(f"\n  {S.INFO}▸{S.R} {S.BOLD}{name}{S.R}")
        for key, value in body.items():
            text = str(value)
            print(f"  {S.MUTED}├─{S.R} {S.GRAY}{key}:{S.R}"
                  + (f" {text}" if "\n" not in text else ""))
            if "\n" in text:
                for line in text.split("\n"):
                    for row in config.wrap_cells(line, width - 3):
                        print(f"  {S.MUTED}│{S.R}    {row}")
    elif kind == "shell" and not full:
        print(f"\n  {S.MUTED}${S.R} {S.WHITE}{name}{S.R}")
        tui._fmt_tool_result(name, body, tui.SHELL_LINES, ref)
    elif kind == "result" and not full:
        tui._fmt_tool_result(name, body, None, ref)
    else:
        if kind == "shell":
            print(f"\n  {S.MUTED}${S.R} {S.WHITE}{name}{S.R}")
        print(f"  {S.MUTED}│{S.R}")
        for line in str(body).split("\n"):
            for row in config.wrap_cells(line, width):
                print(f"  {S.MUTED}│{S.R}  {row}")
        print(f"  {S.MUTED}╰─ {len(str(body)):,} chars{S.R}")
