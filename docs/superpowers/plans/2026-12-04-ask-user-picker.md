# get_user_input Picker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the numbered `get_user_input` prompt with a Claude Code
style picker: arrow keys, option descriptions, Other typed in place,
multiple choice, tabs for several questions, and a review before submit.

**Architecture:** A new `aetheris/picker.py` holds two parts. `Picker` is a
pure state object driven by key names. `run(items)` is a thin prompt_toolkit
`Application` that renders the state and feeds it keys. `tools.py`
normalises the questions into the richer shape and sends them to the
picker. The remote path and the non-terminal path keep the numbered
`_ask_one`.

**Tech Stack:** Python 3.10+, prompt_toolkit 3.0.53 (already required),
script-style tests (`python tests/test_x.py`, a `check()` helper, exit 1 on
failure).

**Spec:** `docs/superpowers/specs/2026-12-04-ask-user-picker-design.md`

## Global Constraints

- The result string to the model is unchanged in shape. A single question
  returns the answer. Several questions return `_format_answers`. A
  multi-choice answer is the labels joined by ", ".
- Cancelled: `[System] User cancelled the questions without answering.`
  Partway through the numbered path, the existing "stopped after" text.
- `header` is at most 12 characters (longer is cut) and defaults to `Q{n}`.
- The Other row's label is `Other`.
- The tool still accepts plain string options and the hidden
  `what_do`/`prompt` form.
- The picker only runs when all of these hold: stdin is a tty,
  `config.PROMPT_TOOLKIT_AVAILABLE`, not `remote.driven()`, and not
  `config.SUBAGENT_DEPTH`.
- `Application(..., erase_when_done=True).run(in_thread=True)`, inside
  `hearing_ctrl_c()` and `config.speaking()`, after
  `_set_aside_type_ahead()`.

## Review Focus

- A label or description wider than the terminal, including CJK text: it
  is cut to the width, never wrapped into a broken frame. (Task 2 test:
  render at width 30.)
- More options than fit the terminal height: the list scrolls to keep the
  cursor visible. (Task 2 test: height 8 with 4 options and descriptions.)
- Submit while a question is unanswered: refused, with the missing tab
  named. (Task 1 test.)
- Other selected with empty text and Enter pressed: not an answer, the
  picker stays. (Task 1 test.)
- A model that sends an `{label}` dict without a description, or a
  description without a label: label-less options are dropped and a
  missing description is "". (Task 3 test.)

---

### Task 1: Picker state

**Files:**
- Create: `aetheris/picker.py`
- Test: `tests/test_picker.py`

**Interfaces:**
- Produces:
  - `Question = dict` with keys `question: str`, `header: str`,
    `options: list[dict]` (each `{"label": str, "description": str}`),
    `multi: bool`.
  - `class Picker(questions: list[dict])` with attributes `tab: int`
    (`len(questions)` = the Submit tab, which exists only when there is
    more than one question), `cursor: int`, `done: bool`,
    `cancelled: bool`, `error: str`. Method `press(key: str) -> None`.
    Keys: `"up" "down" "left" "right" "tab" "s-tab" "enter" "space"
    "escape" "backspace"`, a digit `"1".."9"`, or any other single printable
    character, which is text for Other.
  - `Picker.answers() -> list[str | None]`: per question, the label, the
    ", "-joined labels, or the Other text. None if unanswered.
  - On the Submit tab the cursor is 0 for "Submit answers" and 1 for
    "Cancel".

- [ ] **Step 1: Write the failing tests** in `tests/test_picker.py`:
  - one question: `down`, `enter` → `done` and `answers() == ["B"]`.
  - digit `"2"` chooses the second option directly.
  - Other: `down` ×(len options) to reach Other, type `"h","i"`,
    `backspace`, `"!"`, `enter` → `["h!"]`. Digits typed while on Other
    are text, not choices.
  - Other with empty text plus `enter` → not done, and `error` is set.
  - multi: `space` on 0, `down`, `enter` on 1 → both checked. Toggling
    again unchecks. Labels are joined in option order: `"A, B"`. On a
    multi question Enter toggles, and `right`/`tab` moves on.
  - several questions: choosing on tab 0 moves to tab 1. `left` goes
    back, and the earlier answer is kept and highlighted.
  - Submit tab with question 2 unanswered: `enter` on "Submit answers"
    → not done, `error` names that question's header.
  - Submit after answering everything → `done`, all answers present.
  - `escape` anywhere → `cancelled` and `done`. "Cancel" on the Submit
    tab → `cancelled`.
  - `up` at 0 and `down` at the last row stay put (no wrap).

- [ ] **Step 2: Run it.** `python tests/test_picker.py` → fails at import.

- [ ] **Step 3: Implement `Picker`.** The rows for a question are its
  options, then Other (Other on multi questions too: its text is added as
  one more answer when non-empty). Choosing an option on a single-choice
  question clears Other's text. Choosing with one question sets
  `done`. Choosing with several moves to the next tab, or to Submit after
  the last.

- [ ] **Step 4: Run it.** → `picker checks passed`.

- [ ] **Step 5: Commit** `feat(picker): add key-driven question state`.

### Task 2: Rendering and the prompt_toolkit run

**Files:**
- Modify: `aetheris/picker.py`
- Test: `tests/test_picker.py`

**Interfaces:**
- Consumes: `Picker` from Task 1.
- Produces:
  - `render(p: Picker, width: int, height: int) -> list[tuple[str, str]]`
    gives prompt_toolkit formatted text (style, text) with one row per
    line.
  - `run(questions: list[dict]) -> list[str] | None` returns the answers,
    or None when cancelled. It raises `RuntimeError` when the picker cannot
    start, so the caller can fall back.

- [ ] **Step 1: Write the failing tests:**
  - `render` of a 2-question picker shows the headers and `Submit` on the
    tab row, `❯` on the cursor row, and each description on the row under
    its label.
  - At width 30 no rendered line is wider than 30 cells
    (`prompt_toolkit.utils.get_cwidth`), with a Korean label in the
    options.
  - At height 8, with the cursor on the last option, the cursor row is
    rendered.
  - `run` driven through `create_pipe_input()` and `DummyOutput()` (pass
    `input=`/`output=` through an optional keyword on `run`) with
    `"\x1b[B\r"` returns `["B"]`, and with `"\x1b"` returns None.

- [ ] **Step 2: Run it.** → fails, no `render`.

- [ ] **Step 3: Implement.** Style names map to the `S` palette in
  prompt_toolkit form (`fg:#d97757` accent, `#83a598` info, `#665c54`
  muted, `#928374` gray, `#8ec07c` ok, `#fb4934` err). Layout:
  `Window(FormattedTextControl(...), wrap_lines=False)`.
  `Application(full_screen=False, erase_when_done=True)` with
  `KeyBindings` mapping to `press`, and `<any>` for text. prompt_toolkit's
  default `ttimeoutlen` (0.5s) is kept: the 0.05 first planned here made an
  arrow whose bytes arrive apart (ssh, tmux) read as Esc and cancel every
  answer, so a lone Esc waits half a second and the hint offers Ctrl+C first. Ctrl+C →
  cancelled. The hint line under the body: `Ctrl+C/Esc cancel · ↑↓ move ·
  Enter choose · ←→ tabs`, cancel first so a narrow terminal cuts the rest
  (drop "←→ tabs" for one question, and say "Space/Enter toggle" on multi
  questions).

- [ ] **Step 4: Run it.** → passes.

- [ ] **Step 5: Commit** `feat(picker): render the picker with prompt_toolkit`.

### Task 3: Wire it into get_user_input

**Files:**
- Modify: `aetheris/tools.py` (`_as_option_list`, `_normalise_questions`,
  `_ask_one`, `handle_get_input`)
- Modify: `aetheris/toolspec.py` (`get_user_input` description and the
  `questions` param)
- Test: `tests/test_picker.py`, existing `tests/test_registry.py`

**Interfaces:**
- Consumes: `picker.run`.
- Produces: `_normalise_questions(...) -> list[Question]` (the Task 1
  shape). `_ask_one(item: Question, index: int, total: int) -> str | None`.

- [ ] **Step 1: Write the failing tests:**
  - `_normalise_questions(None, None, [{"question": "q", "header":
    "a very long header", "multiSelect": True, "options": ["A", {"label":
    "B", "description": "b"}, {"description": "x"}]}])` gives header
    `"a very long "` (12 characters), `multi` True, options
    `[{"label":"A","description":""},{"label":"B","description":"b"}]`.
  - The legacy `what_do="q", prompt=["x","y"]` still gives options x, y
    and header `Q1`.
  - `handle_get_input` with `tools.picker.run` stubbed to return
    `["A, B"]` returns `"A, B"`. Stubbed to return None, it returns the
    cancelled text. Stubbed to raise `RuntimeError`, it falls back to
    `_ask_one` (stub `input` to `"1"`) and returns `"A"`.
  - The numbered path on a multi question: `input` gives `"1,2"`, and the
    result is `"A, B"`.

- [ ] **Step 2: Run it.** → fails.

- [ ] **Step 3: Implement.**
  - `handle_get_input` tries `picker.run(items)` when the Global
    Constraints conditions hold. On None it returns the cancelled text.
    On `RuntimeError` it falls back to the loop over `_ask_one`. After a
    picker run, print one summary line per question,
    `  ? {header} › {answer}`.
  - `_ask_one` shows `label` plus a dimmed description line. The remote
    buttons use `label - description`. On a multi question it asks free
    text, splits on commas, maps numbers to labels and keeps other words
    as typed.
  - The toolspec `questions` description names `header` (≤12 chars),
    `multiSelect`, and options as `{"label", "description"}`, with plain
    strings still allowed. "Other" is added automatically: do not add one.

- [ ] **Step 4: Run** `tests/test_picker.py`, `test_registry.py`,
  `test_subagent.py`, `test_toolspin.py`, `test_compat.py` → all pass.

- [ ] **Step 5: Commit** `feat(tools): ask get_user_input questions with the picker`.

### Task 4: Real terminal check, docs, full suite

**Files:**
- Test: `tests/test_picker.py` (pty section, POSIX only)
- Modify: `docs/tools.md`, `CHANGELOG.md` (Unreleased)

- [ ] **Step 1: Write the pty test.** Spawn a child process that calls
  `tools.handle_get_input` on two questions, send `\x1b[B`, `\r`,
  `1`, then `\r` on Submit, and read the child's printed result:
  `"1. … -> B"` and `"2. … -> …"` with the right labels. Skip on
  Windows.
- [ ] **Step 2: Run it** → passes.
- [ ] **Step 3: Docs.** `docs/tools.md` gets the new schema and the keys.
  The CHANGELOG gets one bullet. `tests/test_docs.py` may require new
  test files to be listed: run it and follow its message.
- [ ] **Step 4: Run every `tests/test_*.py`** → only `test_images` fails,
  as before.
- [ ] **Step 5: Commit** `docs(tools): describe the question picker`.
