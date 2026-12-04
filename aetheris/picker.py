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

OTHER = "Other"


class Picker:
    """Where the cursor is and what has been chosen, moved by key names.

    Keys: "up" "down" "left" "right" "tab" "s-tab" "enter" "space" "escape"
    "backspace", a digit, or any other single printable character (text for
    the Other row). `tab == len(questions)` is the Submit tab, which exists
    only when there is more than one question.
    """

    def __init__(self, questions: list[dict]):
        self.questions = questions
        self.tab = 0
        self.cursor = 0
        self.done = False
        self.cancelled = False
        self.error = ""
        count = len(questions)
        self.chosen: list[int | None] = [None] * count   # single choice: a row
        self.checked: list[set[int]] = [set() for _ in questions]
        self.other = [""] * count

    # -- reading the state -------------------------------------------------

    @property
    def on_submit(self) -> bool:
        return self.tab == len(self.questions)

    def rows(self) -> int:
        if self.on_submit:
            return 2                    # "Submit answers", "Cancel"
        return len(self.questions[self.tab]["options"]) + 1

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
        self.error = ""
        if key == "escape":
            self.done = self.cancelled = True
        elif key == "up":
            self.cursor = max(0, self.cursor - 1)
        elif key == "down":
            self.cursor = min(self.rows() - 1, self.cursor + 1)
        elif key in ("left", "s-tab"):
            self._go(self.tab - 1)
        elif key in ("right", "tab"):
            self._next()
        elif self.on_submit:
            if key == "enter":
                self._submit() if self.cursor == 0 else self._cancel()
        elif self.cursor == self.other_row():
            self._on_other(key)
        elif key in ("enter", "space"):
            self._choose(self.cursor)
        elif key.isdigit():
            row = int(key) - 1
            if 0 <= row < self.other_row():
                self.cursor = row
                self._choose(row)
            elif row == self.other_row():
                self.cursor = row       # the Other row, to be typed into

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
