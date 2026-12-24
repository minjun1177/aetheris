"""The question picker behind `get_user_input`, after Claude Code's.

A question used to be a numbered list and a prompt: type a number, press
Enter, and for an answer of your own pick "Custom Input" first and then type
it. Several questions came one after another with no way back. Here the
arrows move, Enter chooses, the last row is Other and takes the answer typed
into it, a multi-choice question has checkboxes, and several questions are
tabs that end in a Submit tab showing every answer before it is sent.

`Picker` is the whole of the behaviour and knows nothing of terminals: it is
given key names and keeps the state. `run` puts it on the screen.

A question is `{"question", "header", "options": [{"label", "description"}],
"multi"}` - the shape `tools._normalise_questions` hands over.
"""

import re

from aetheris.config import S

OTHER = "Other"


class Picker:
    """Where the cursor is and what has been chosen, moved by key names.

    Keys: "up" "down" "left" "right" "tab" "s-tab" "enter" "space" "escape"
    "backspace" "pageup" "pagedown" "home" "end", a digit, or any other single printable character (text for
    the Other row). `tab == len(questions)` is the Submit tab, which exists
    only when there is more than one question.
    """

    def __init__(self, questions: list[dict], tabs: bool = False):
        self.questions = questions
        # Tabs to look through, not questions to answer: no Submit tab, Enter
        # on a row ends it, and typing filters the tab's rows.
        self.tabs = tabs
        self.search = [""] * len(questions)
        self.tab = 0
        self.cursor = 0
        self.done = False
        self.cancelled = False
        self.error = ""
        count = len(questions)
        self.chosen: list[int | None] = [None] * count   # single choice: a row
        self.checked: list[set[int]] = [set() for _ in questions]
        self.other = [""] * count
        self.expanded: set[int] = set()     # checklist rows showing their details

    # -- reading the state -------------------------------------------------

    @property
    def on_submit(self) -> bool:
        return not self.tabs and self.tab == len(self.questions)

    def visible(self, tab: int | None = None) -> list[int]:
        """The rows of a tab its search leaves, by their place in `options`."""
        tab = self.tab if tab is None else tab
        options = self.questions[tab]["options"]
        words = self.search[tab].lower().split()
        return [i for i, option in enumerate(options)
                if all(word in f"{option['label']} {option.get('description', '')}".lower()
                       for word in words)]

    def rows(self) -> int:
        if self.on_submit:
            return 2                    # "Submit answers", "Cancel"
        if self.tabs:
            return len(self.visible())
        plain = self.questions[self.tab].get("plain")       # a list to browse: no Other
        return len(self.questions[self.tab]["options"]) + (0 if plain else 1)

    def other_row(self, tab: int | None = None) -> int:
        return len(self.questions[self.tab if tab is None else tab]["options"])

    def answer(self, index: int) -> str | None:
        q = self.questions[index]
        typed = self.other[index].strip()
        if q.get("multi"):
            labels = [q["options"][i]["label"] for i in sorted(self.checked[index])]
            labels += [typed] if typed else []
            return ", ".join(labels) or None
        row = self.chosen[index]
        if row is None:
            return None
        return typed if row == self.other_row(index) else q["options"][row]["label"]

    def answers(self) -> list[str | None]:
        return [self.answer(i) for i in range(len(self.questions))]

    # -- keys ----------------------------------------------------------------

    def press(self, key: str) -> None:
        if self.done:
            return
        warned, self.error = self.error, ""
        checklist = not self.on_submit and self.questions[self.tab].get("confirm")
        if checklist and key in ("tab", "right", "left", "s-tab"):
            # One tab only: these move, they do not end the checklist.
            key = "down" if key in ("tab", "right") else "up"
        if key == "escape":
            self.done = self.cancelled = True
        elif self.tabs and key not in ("up", "down", "pageup", "pagedown", "home", "end",
                                       "left", "right", "tab", "s-tab"):
            self._on_tabs(key)
        elif key == "up":
            self.cursor = max(0, self.cursor - 1)
        elif key == "down":
            self.cursor = max(0, min(self.rows() - 1, self.cursor + 1))
        elif key in ("pageup", "pagedown", "home", "end"):
            # A long list: ten rows a page is near enough without knowing the height.
            target = {"pageup": self.cursor - 10, "pagedown": self.cursor + 10,
                      "home": 0, "end": self.rows() - 1}[key]
            self.cursor = max(0, min(self.rows() - 1, target))
        elif key in ("left", "s-tab"):
            self._go(self.tab - 1)
        elif key in ("right", "tab"):
            self._next()
        elif self.on_submit:
            if key == "enter":
                self._submit() if self.cursor == 0 else self._cancel()
        elif checklist:
            self._on_checklist(key, warned)
        elif self.cursor == self.other_row() and not self.questions[self.tab].get("plain"):
            self._on_other(key)
        elif key in ("enter", "space"):
            self._choose(self.cursor)
        elif key.isdecimal():
            row = int(key) - 1
            if 0 <= row < self.other_row():
                self.cursor = row
                self._choose(row)
            elif row == self.other_row() and not self.questions[self.tab].get("plain"):
                self.cursor = row       # the Other row, to be typed into

    _NONE_CHECKED = "Nothing is checked, so none of these will be used. Enter again to confirm."

    def _on_checklist(self, key: str, warned: str = "") -> None:
        """A checklist (`"confirm"`): the last row ends it, `a` toggles every row."""
        tab = self.tab
        every = set(range(self.other_row()))
        if key == "enter" and self.cursor == self.other_row():
            # None checked is an answer - use none of them - but one a quick
            # Enter gives by accident, so it is asked for twice.
            if self.checked[tab] or warned == self._NONE_CHECKED:
                self.done = True
            else:
                self.error = self._NONE_CHECKED
        elif key in ("enter", "space") and self.cursor < self.other_row():
            self.checked[tab] ^= {self.cursor}
        elif key == "a":
            self.checked[tab] = set() if self.checked[tab] == every else every
        elif key == "v" and self.cursor < self.other_row() \
                and self.questions[tab]["options"][self.cursor].get("details"):
            self.expanded ^= {self.cursor}      # the whole of what was cut short
        elif key.isdecimal() and 1 <= int(key) <= len(every) + 1:
            self.cursor = int(key) - 1
            if self.cursor < self.other_row():
                self.checked[tab] ^= {self.cursor}

    def _on_tabs(self, key: str) -> None:
        """Enter picks the row; anything typed searches this tab."""
        tab = self.tab
        if key == "enter":
            shown = self.visible()
            if shown:
                self.chosen[tab] = shown[min(self.cursor, len(shown) - 1)]
                self.done = True
            return
        if key == "backspace":
            self.search[tab] = self.search[tab][:-1]
        elif key == "space":
            self.search[tab] += " "
        elif len(key) == 1 and key.isprintable():
            self.search[tab] += key
        else:
            return
        self.cursor = 0

    def _on_other(self, key: str) -> None:
        tab = self.tab
        if key == "backspace":
            self.other[tab] = self.other[tab][:-1]
        elif key == "space":
            self.other[tab] += " "
        elif key == "enter":
            if self.questions[tab].get("multi"):
                self._next()
            elif not self.other[tab].strip():
                self.error = "Type an answer, or pick one of the options."
            else:
                self.chosen[tab] = self.cursor
                self._next()
        elif len(key) == 1 and key.isprintable():
            self.other[tab] += key

    def _choose(self, row: int) -> None:
        tab = self.tab
        if self.questions[tab].get("multi"):
            self.checked[tab] ^= {row}
            return
        self.chosen[tab] = row
        self.other[tab] = ""            # a picked option replaces typed text
        self._next()

    def _next(self) -> None:
        if len(self.questions) == 1:
            self._submit()
        else:
            self._go(self.tab + 1)

    def _go(self, tab: int) -> None:
        if self.tabs:
            self.tab = tab % len(self.questions)
            self.cursor = 0
            return
        last = len(self.questions) if len(self.questions) > 1 else 0
        self.tab = max(0, min(last, tab))
        if self.on_submit:
            self.cursor = 0
            return
        row = self.chosen[self.tab]
        checked = self.checked[self.tab]
        self.cursor = row if row is not None else min(checked) if checked else 0

    def _submit(self) -> None:
        missing = [q.get("header") or q["question"]
                   for q, a in zip(self.questions, self.answers()) if a is None]
        if missing:
            self.error = f"Not answered yet: {', '.join(missing)}"
            return
        self.done = True

    def _cancel(self) -> None:
        self.done = self.cancelled = True


# ---------------------------------------------------------------------------
# on the screen
# ---------------------------------------------------------------------------

# The `S` palette, in the spelling prompt_toolkit takes.
STYLE = {
    "accent": "fg:#d97757",
    "info": "fg:#83a598",
    "muted": "fg:#665c54",
    "gray": "fg:#928374",
    "ok": "fg:#8ec07c",
    "err": "fg:#fb4934",
    "bold": "bold",
    "tab": "fg:#928374",
    "tab.on": "reverse bold",
}


def _styles() -> dict:
    """`STYLE` with the grey in use: a light terminal has a darker one."""
    gray = "fg:#%02x%02x%02x" % tuple(map(int, re.findall(r"\d+", S.GRAY)[-3:]))
    return {**STYLE, "gray": gray, "tab": gray}


def _clip(line: list, width: int) -> list:
    """`line`'s fragments, cut to `width` cells - a wide character is two."""
    from prompt_toolkit.utils import get_cwidth
    out, used = [], 0
    for style, text in line:
        kept = ""
        for ch in text:
            cells = get_cwidth(ch)
            if used + cells > width:
                break
            kept += ch
            used += cells
        if kept:
            out.append((style, kept))
        if len(kept) < len(text):
            break
    return out


def _tab_row(p: Picker) -> list:
    if p.tabs:
        row = [("", "  ")]
        for i, q in enumerate(p.questions):
            row.append(("class:tab.on" if i == p.tab else "class:tab", f" {q['header']} "))
            row.append(("", " "))
        return row
    row = [("class:muted", "  ← ")]
    for i, q in enumerate(p.questions):
        mark = "☒" if p.answer(i) is not None else "☐"
        row.append(("class:tab.on" if i == p.tab else "class:tab", f" {mark} {q['header']} "))
        row.append(("", " "))
    row.append(("class:tab.on" if p.on_submit else "class:ok", " ✔ Submit "))
    row.append(("class:muted", " →"))
    return row


def _wrapped(text: str, width: int) -> list[str]:
    """`text` in pieces of at most `width` cells: a command has no spaces to break at."""
    from prompt_toolkit.utils import get_cwidth
    pieces, piece, used = [], "", 0
    for ch in text:
        cells = get_cwidth(ch)
        if used + cells > width and piece:
            pieces.append(piece)
            piece, used = "", 0
        piece += ch
        used += cells
    return pieces + [piece] if piece or not pieces else pieces


def _option_rows(p: Picker, width: int = 10_000) -> tuple[list, int]:
    """The rows under the question, and which of them the cursor is on."""
    q = p.questions[p.tab]
    multi = q.get("multi")
    rows, at = [], 0
    if p.tabs:
        shown = p.visible()
        if not shown:
            rows.append([("class:muted", "    " + (q.get("empty") or "Nothing here")
                          + (" matches" if p.search[p.tab] else ""))])
        for place, i in enumerate(shown):
            option = q["options"][i]
            here = place == p.cursor
            if here:
                at = len(rows)
            rows.append([("class:accent", "  ❯ " if here else "    "),
                         ("class:accent" if here else "", option["label"])])
            if option.get("description"):
                rows.append([("class:gray", f"      {option['description']}")])
        return rows, at
    for i, option in enumerate(q["options"]):
        here = i == p.cursor
        picked = i in p.checked[p.tab] if multi else p.chosen[p.tab] == i
        box = ("[✓] " if picked else "[ ] ") if multi else ""
        if here:
            at = len(rows)
        rows.append([("class:accent", "  ❯ " if here else "    "),
                     ("class:accent" if here else "", f"{i + 1}. {box}{option['label']}"),
                     ("class:ok", " ✔" if picked and not multi else "")])
        if option.get("description"):
            rows.append([("class:gray", f"       {option['description']}")])
        if i in p.expanded:
            for detail in option.get("details") or ():
                for piece in _wrapped(detail, max(10, width - 9)):
                    rows.append([("class:gray", f"         {piece}")])
    if q.get("plain"):
        return rows, at
    here = p.cursor == p.other_row()
    if here:
        at = len(rows)
    if q.get("confirm"):
        rows.append([("class:accent", "  ❯ " if here else "    "),
                     ("class:ok" if here else "class:gray", f"{p.other_row() + 1}. ✔ {q['confirm']}")])
        return rows, at
    typed = p.other[p.tab]
    rows.append([("class:accent", "  ❯ " if here else "    "),
                 ("class:accent" if here else "class:gray",
                  f"{p.other_row() + 1}. {OTHER}" + (": " if here or typed else "")),
                 ("", typed), ("reverse", " " if here else "")])
    return rows, at


def _review_rows(p: Picker) -> tuple[list, int]:
    rows = []
    for q, answer in zip(p.questions, p.answers()):
        rows.append([("class:muted", "  ● "), ("class:bold", q["header"]), ("class:muted", " › "),
                     ("", answer) if answer is not None else ("class:err", "not answered")])
    rows.append([])
    at = len(rows) + p.cursor
    for i, label in enumerate(("Submit answers", "Cancel")):
        here = i == p.cursor
        rows.append([("class:accent", "  ❯ " if here else "    "),
                     ("class:accent" if here else "", f"{i + 1}. {label}")])
    return rows, at


def render(p: Picker, width: int, height: int) -> list:
    """The picker as prompt_toolkit formatted text, fitted to `width` x `height`."""
    top = [_tab_row(p), []] if len(p.questions) > 1 else []
    if p.on_submit:
        top.append([("class:bold", "  Review your answers")])
        body, at = _review_rows(p)
    else:
        top.append([("class:info", "  ? "), ("class:bold", p.questions[p.tab]["question"])])
        if p.tabs:
            top.append([("class:muted", "  Search: "), ("", p.search[p.tab]), ("reverse", " ")])
        body, at = _option_rows(p, width)
    top.append([])
    # How to get out comes first: a narrow terminal cuts the line from the end.
    keys = "Ctrl+C/Esc cancel · ↑↓ move · "
    if p.tabs:
        keys = (f"Esc close · ↑↓ move · ←→/Tab tabs · type to search · "
                f"Enter {p.questions[p.tab].get('enter', 'opens it')}")
    elif not p.on_submit and p.questions[p.tab].get("confirm"):
        keys += f"Space toggle · a all · Enter on {p.questions[p.tab]['confirm']}"
        if any(o.get("details") for o in p.questions[p.tab]["options"]):
            keys += " · v full"
    elif not p.on_submit and p.questions[p.tab].get("multi"):
        keys += "Space/Enter toggle · → next"
    elif not p.on_submit and p.questions[p.tab].get("plain"):
        keys += f"PgUp/PgDn page · Enter {p.questions[p.tab].get('enter', 'shows one in full')}"
    else:
        keys += "Enter choose"
    if not p.on_submit and len(p.questions) > 1 and not p.tabs:
        keys += " · ←→ tabs"
    bottom = [[], [("class:err", f"  {p.error}")]] if p.error else [[]]
    bottom.append([("class:gray", _fit_keys(f"  {keys}", width))])
    # A list taller than the terminal scrolls, keeping the cursor row and the
    # description under it on screen.
    room = max(2, height - len(top) - len(bottom))
    start = max(0, min(at - room + 2, len(body) - room))
    lines = top + body[start:start + room] + bottom
    out = []
    for i, line in enumerate(lines[:max(1, height)]):
        if i:
            out.append(("", "\n"))
        out.extend(_clip(line, max(1, width)))
    return out


def run(questions: list[dict], input=None, output=None) -> list[str] | None:
    """Ask `questions` on the terminal; the answers, or None if cancelled.

    In its own thread: a tool runs inside the turn's asyncio loop, and
    `Application.run` will not start a second loop in the same thread.
    Raises RuntimeError when the picker could not be shown at all.
    """
    state = _drive(Picker(questions), input, output)
    return None if state.cancelled else state.answers()


def checklist(question: str, labels, descriptions=None, confirm: str = "Approve",
              input=None, output=None, details=None) -> list[int] | None:
    """Rows to check, ending in `confirm`: the checked row numbers, or None on Esc.

    `details[i]`, lines of row i too long for one line, are shown whole under it
    while `v` has it open. Raises RuntimeError when it could not be shown, as
    `run` does.
    """
    descriptions = list(descriptions or [])
    details = list(details or [])
    options = [{"label": label, "description": descriptions[i] if i < len(descriptions) else "",
                "details": list(details[i]) if i < len(details) else []}
               for i, label in enumerate(labels)]
    state = _drive(Picker([{"question": question, "header": question, "options": options,
                            "multi": True, "confirm": confirm}]), input, output)
    return None if state.cancelled else sorted(state.checked[0])


def browse(question: str, labels, descriptions=None, input=None, output=None,
           enter: str = "shows one in full") -> int | None:
    """A long list to move through: the row Enter was pressed on, or None on Esc.

    No Other row and no checkboxes - for looking, not answering. Raises
    RuntimeError when it could not be shown, as `run` does.
    """
    descriptions = list(descriptions or [])
    options = [{"label": label, "description": descriptions[i] if i < len(descriptions) else ""}
               for i, label in enumerate(labels)]
    state = _drive(Picker([{"question": question, "header": question, "options": options,
                            "plain": True, "enter": enter}]), input, output)
    return None if state.cancelled else state.chosen[0]


def browse_tabs(tabs: list, start: int = 0, input=None, output=None,
                searches: dict = None) -> tuple | None:
    """Tabs of rows to look through: (tab, row) where Enter was pressed, or None on Esc.

    Each tab is a dict: `header` (its name on the tab line), `question` (the
    line under it), `options` [{label, description}], and optionally `enter`
    (what Enter does, for the key line) and `empty` (said when it has no rows).
    Typing searches the tab's rows; `searches` {tab: text} starts with some
    typed. Raises RuntimeError when it could not be shown, as `run` does."""
    state = Picker([dict(tab, plain=True) for tab in tabs], tabs=True)
    state.tab = max(0, min(start, len(tabs) - 1))
    for tab, text in (searches or {}).items():
        state.search[tab] = text
    state = _drive(state, input, output)
    if state.cancelled or state.chosen[state.tab] is None:
        return None
    return state.tab, state.chosen[state.tab]


# OSC sequences, CSI sequences other than colour (`m`), other ESC sequences,
# and the C0 controls a viewer cannot draw. Tab and newline are kept.
_NOT_COLOUR = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-9;?]*[A-Za-ln-z@`]"
                         r"|\x1b[^\[\]]|[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")


def _fit_keys(keys: str, width: int) -> str:
    """A key line cut to `width` a whole entry at a time, not mid-word."""
    from prompt_toolkit.utils import get_cwidth
    while get_cwidth(keys) > width and " · " in keys:
        keys = keys.rsplit(" · ", 1)[0]
    return keys


class Pager:
    """Text taller than the terminal, to scroll through - moved by key names.

    Keys: "up" "down" "pageup" "pagedown" "space" "home" "end", and "q"
    "escape" "enter" to close. Knows nothing of terminals: `render_page` tells
    it how wide a row and how tall a page is.
    """

    def __init__(self, text: str):
        # What follows a `\r` was drawn over what preceded it - a spinner's
        # frames - so only the last of them is the line. A `\r` that ends the
        # line is a CRLF, not an overdraw, and used to blank the whole line.
        # Colours are drawn; every other escape and control is dropped, not
        # shown as `25lhidden25h`.
        text = _NOT_COLOUR.sub("", text)
        self.text = "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1]
                              for line in text.rstrip().expandtabs().split("\n"))
        self.top = 0
        self.page = 1               # body rows in the last drawing
        self.done = False
        self._wrapped: tuple = (None, [])

    def rows(self, width: int) -> list:
        """The text as rows of fragments no wider than `width` cells."""
        if self._wrapped[0] != width:
            from prompt_toolkit.formatted_text import ANSI, split_lines, to_formatted_text
            from prompt_toolkit.utils import get_cwidth
            rows = []
            for line in split_lines(to_formatted_text(ANSI(self.text))):
                row, used = [], 0
                for style, text, *_ in line:
                    for ch in text:
                        cells = get_cwidth(ch)
                        if row and used + cells > width:
                            rows.append(row)
                            row, used = [], 0
                        row.append((style, ch))
                        used += cells
                rows.append(row)
            self._wrapped = (width, rows)
        return self._wrapped[1]

    def _keep_inside(self) -> None:
        last = max(0, len(self._wrapped[1]) - self.page)
        self.top = max(0, min(self.top, last))

    def press(self, key: str) -> None:
        if key in ("q", "escape", "enter"):
            self.done = True
            return
        moves = {"up": -1, "down": 1, "pageup": -self.page, "pagedown": self.page,
                 "space": self.page, "home": -len(self._wrapped[1]),
                 "end": len(self._wrapped[1])}
        if key in moves:
            self.top += moves[key]
            self._keep_inside()


def render_page(p: Pager, title: str, width: int, height: int) -> list:
    """The viewer as formatted text, exactly `height` rows: title, text, blank, keys."""
    width, height = max(1, width), max(4, height)
    rows = p.rows(width)
    p.page = height - 3
    p._keep_inside()
    shown = rows[p.top:p.top + p.page]
    end = p.top + len(shown)
    # How to get out comes first: a narrow terminal cuts the line from the end.
    keys = f"  q/Esc close · lines {p.top + 1}-{end} / {len(rows)} · ↑↓ PgUp/PgDn Home/End"
    lines = ([[("class:accent bold", f"  {title}")]] + shown
             + [[]] * (p.page - len(shown)) + [[], [("class:gray", _fit_keys(keys, width))]])
    out = []
    for i, line in enumerate(lines):
        if i:
            out.append(("", "\n"))
        out.extend(_clip(line, width))
    return out


def page(title: str, text: str, input=None, output=None) -> None:
    """Show `text` in a full-screen viewer until it is closed.

    The alternate screen: closing it puts back the screen as it was, so the
    text never joins the scrollback. Raises RuntimeError when it could not be
    shown, as `run` does.
    """
    try:
        from prompt_toolkit.application import Application, get_app
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout, Window
        from prompt_toolkit.styles import Style
    except ImportError as error:
        raise RuntimeError(f"prompt_toolkit is not available: {error}") from error

    state = Pager(text)
    keys = KeyBindings()

    def bind(spelling: str, name: str) -> None:
        @keys.add(spelling)
        def _(event):
            state.press(name)
            if state.done:
                event.app.exit()

    for spelling, name in (("up", "up"), ("down", "down"), ("pageup", "pageup"),
                           ("pagedown", "pagedown"), ("space", "space"), ("home", "home"),
                           ("end", "end"), ("q", "q"), ("escape", "escape"),
                           ("enter", "enter"), ("c-c", "escape")):
        bind(spelling, name)

    def draw():
        size = get_app().output.get_size()
        return render_page(state, title, size.columns, size.rows)

    try:
        if output is None:
            from aetheris import config, remote, screen
            output = config.create_output(stdout=screen.beneath(remote.unmirrored_stdout()))
    except Exception as error:
        raise RuntimeError(f"no terminal to draw the viewer on: {error}") from error
    def wheel(up: bool) -> None:
        for _ in range(3):
            state.press("up" if up else "down")
    app = Application(layout=Layout(Window(_selectable(draw, Selection(wheel)), wrap_lines=False)),
                      key_bindings=keys, style=Style.from_dict(_styles()),
                      full_screen=True, mouse_support=_mouse_wanted(),
                      input=input, output=output)
    try:
        app.run(in_thread=True)
    except Exception as error:
        raise RuntimeError(f"the viewer failed: {error}") from error


class Selection:
    """A drag with the mouse over what a picker or the viewer draws, copied
    when the button comes up - what a drag does at the prompt (`promptkeys`).

    Only with `MOUSE_SELECT` on, as there: the mouse is then the program's,
    and the terminal's own selection takes Shift. The wheel moves the list.
    `lit` is given the drawing and returns it with the selection lit, and
    the copy's note over the key line for a moment.
    """

    FLASH = 0.35              # seconds a copied selection stays lit
    NOTE_SECONDS = 2.5        # ... and its note stays over the key line

    def __init__(self, on_wheel=None):
        self.on_wheel = on_wheel          # called with True for up, False for down
        self.ends = None                  # [(row, column) where it began, where it is]
        self.held = False
        self.note = ""
        self.lines: list[str] = []        # the rows last drawn, as plain text

    def _span(self, row: int) -> tuple:
        (r0, c0), (r1, c1) = sorted(self.ends)
        return (c0 if row == r0 else 0), (c1 if row == r1 else 10 ** 6)

    def _chosen(self, row: int) -> bool:
        return bool(self.ends) and self.ends[0] != self.ends[1] \
            and min(self.ends)[0] <= row <= max(self.ends)[0]

    def lit(self, fragments: list) -> list:
        from prompt_toolkit.utils import get_cwidth
        lines = [[]]
        for style, text, *_ in fragments:
            for i, part in enumerate(text.split("\n")):
                if i:
                    lines.append([])
                if part:
                    lines[-1].append((style, part))
        if self.note:
            lines[-1] = [("class:gray", f"  {self.note}")]
        self.lines = ["".join(text for _, text in line) for line in lines]
        out = []
        for row, line in enumerate(lines):
            if row:
                out.append(("", "\n"))
            if not self._chosen(row):
                out.extend(line)
                continue
            start, end = self._span(row)
            column = 0
            for style, text in line:
                for char in text:
                    out.append((f"{style} reverse" if start <= column <= end else style, char))
                    column += get_cwidth(char)
        return out

    def text(self) -> str:
        """What the selection covers, each row without its trailing spaces."""
        from prompt_toolkit.utils import get_cwidth
        picked = []
        for row in range(len(self.lines)):
            if not self._chosen(row):
                continue
            start, end = self._span(row)
            column, chars = 0, []
            for char in self.lines[row]:
                if start <= column <= end:
                    chars.append(char)
                column += get_cwidth(char)
            picked.append("".join(chars).rstrip())
        return "\n".join(picked).strip("\n")

    def mouse(self, event) -> None:
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType as Kind
        point = (event.position.y, event.position.x)
        if event.event_type in (Kind.SCROLL_UP, Kind.SCROLL_DOWN):
            if self.on_wheel is not None:
                self.on_wheel(event.event_type == Kind.SCROLL_UP)
        elif event.event_type == Kind.MOUSE_DOWN and event.button == MouseButton.LEFT:
            self.ends, self.held, self.note = [point, point], True, ""
        elif event.event_type == Kind.MOUSE_MOVE and self.held:
            self.ends[1] = point
        elif event.event_type == Kind.MOUSE_UP and self.held:
            self.held = False
            self.ends[1] = point
            if self.ends[0] == self.ends[1]:
                self.ends = None              # a click, not a drag
            else:
                self._copy()

    def _copy(self) -> None:
        from prompt_toolkit.application import get_app
        from aetheris import screen
        text = self.text()
        if not text:
            self.ends = None
            return
        app = get_app()
        took = screen.copy(text)
        asked = screen.osc52(text)
        if asked:
            app.output.write_raw(asked)
            app.output.flush()
        size = f"{text.count(chr(10)) + 1} lines" if "\n" in text else f"{len(text)} characters"
        # The terminal never says whether it took an OSC 52, so that is not "copied".
        self.note = (f"⧉ copied {size}" if took else f"⧉ {size} sent to the terminal to copy"
                     if asked else "⧉ nothing here can reach the clipboard")
        ends, note = self.ends, self.note

        def unlight():
            if self.ends is ends:
                self.ends = None
            app.invalidate()

        def unsay():
            if self.note == note:
                self.note = ""
            app.invalidate()
        try:
            app.loop.call_later(self.FLASH, unlight)
            app.loop.call_later(self.NOTE_SECONDS, unsay)
        except Exception:
            self.ends = None


def _selectable(draw, selection: Selection):
    """A control drawing `draw()`, its drags going to `selection`."""
    from prompt_toolkit.layout.controls import FormattedTextControl

    class Control(FormattedTextControl):
        def mouse_handler(self, mouse_event):
            try:
                selection.mouse(mouse_event)
            except Exception:
                selection.ends, selection.held = None, False   # a convenience: never what closes it
            return None

    return Control(lambda: selection.lit(draw()))


def _mouse_wanted() -> bool:
    try:
        from aetheris import config
        return bool(config.MOUSE_SELECT)
    except Exception:
        return False


def _tall(state: Picker, width: int, rows: int) -> bool:
    """Whether any tab of `state`, whole, needs more than half the terminal.

    Such a picker is drawn on the alternate screen. Drawn in line, it scrolls
    what was printed off the top, and erasing it when done leaves the prompt
    at the top of an empty screen.
    """
    tab, tallest = state.tab, 0
    try:
        for state.tab in range(len(state.questions)):
            lines = sum(1 for _, text in render(state, width, 10 ** 6) if text == "\n") + 1
            tallest = max(tallest, lines)
    finally:
        state.tab = tab
    return tallest > rows // 2


def _drive(state: Picker, input=None, output=None) -> Picker:
    """Show `state` on the terminal until it is done; the same `state`, answered."""
    try:
        from prompt_toolkit.application import Application, get_app
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout, Window
        from prompt_toolkit.styles import Style
    except ImportError as error:
        raise RuntimeError(f"prompt_toolkit is not available: {error}") from error

    keys = KeyBindings()

    def bind(spelling: str, name: str) -> None:
        @keys.add(spelling)
        def _(event):
            state.press(name)
            if state.done:
                event.app.exit()

    for spelling, name in (("up", "up"), ("down", "down"), ("left", "left"),
                           ("right", "right"), ("tab", "tab"), ("s-tab", "s-tab"),
                           ("enter", "enter"), ("escape", "escape"), ("c-c", "escape"),
                           ("backspace", "backspace"), ("pageup", "pageup"),
                           ("pagedown", "pagedown"), ("home", "home"), ("end", "end")):
        bind(spelling, name)

    @keys.add("<any>")
    def _(event):
        text = event.data
        if len(text) == 1 and text.isprintable():
            state.press("space" if text == " " else text)
            if state.done:
                event.app.exit()

    @keys.add("<bracketed-paste>")
    def _(event):
        if not state.on_submit and not state.questions[state.tab].get("confirm"):
            # Pasted text is an answer of one's own: into Other, wherever the
            # cursor was, and a pasted line break is a space.
            state.cursor = state.other_row()
            for ch in event.data.replace("\r\n", " ").replace("\n", " ").replace("\r", " "):
                if ch.isprintable():
                    state.press("space" if ch == " " else ch)

    def draw():
        size = get_app().output.get_size()
        return render(state, size.columns, size.rows - 1)

    try:
        if output is None:
            from aetheris import config, remote, screen
            # Past the remote's mirror and beneath the recorder, as the main
            # prompt is: its redraws are not what the program printed.
            output = config.create_output(stdout=screen.beneath(remote.unmirrored_stdout()))
    except Exception as error:
        raise RuntimeError(f"no terminal to draw the picker on: {error}") from error
    size = output.get_size()
    selection = Selection(lambda up: state.press("up" if up else "down"))
    app = Application(layout=Layout(Window(_selectable(draw, selection), wrap_lines=False,
                                           dont_extend_height=True)),
                      key_bindings=keys, style=Style.from_dict(_styles()),
                      full_screen=_tall(state, size.columns, size.rows), erase_when_done=True,
                      mouse_support=_mouse_wanted(), input=input, output=output)
    # prompt_toolkit's own 0.5s wait after Esc is kept: shorter, an arrow whose
    # bytes arrive apart (ssh, tmux) reads as Esc and cancels every answer.
    try:
        app.run(in_thread=True)
    except Exception as error:
        raise RuntimeError(f"the question picker failed: {error}") from error
    return state
