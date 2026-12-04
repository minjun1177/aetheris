# get_user_input: a Claude Code style picker

## Intent

The question tool (`get_user_input`) was reported as awkward to use. Picking
an option takes typing a number and pressing Enter. Typing your own answer
takes two steps. Several questions are asked one after another with no way
back. The interaction should follow Claude Code's AskUserQuestion, which
people already know.

## Goals

- **Arrow keys pick.** ↑/↓ move the highlight, Enter chooses. Number keys
  1-9 choose directly.
- **A one-line description per option**, shown dimmed under its label.
- **"Other" types in place.** The last row is always "Other". When it is
  highlighted, typing goes straight into it, and Enter submits the text.
- **Multiple choice.** A question with `multiSelect` shows checkboxes.
  Space or Enter toggles the highlighted option.
- **Tabs for several questions.** With more than one question, a tab bar
  sits on top, one tab per question (its `header`) and a final Submit tab.
  ←/→ and Tab/Shift+Tab switch tabs, and each tab is marked once it is
  answered. Answering a single-choice question moves to the next tab.
- **Review, then submit.** The Submit tab lists every question with its
  answer and offers "Submit answers" or "Cancel". Unanswered questions are
  flagged there, and Submit is refused until each one has an answer.
- A single question has no tab bar and no review: choosing answers it, as
  in Claude Code.
- Esc or Ctrl+C cancels the whole set. The model then gets the same
  "[System] User cancelled ..." result it gets today.

```
  ← ☒ Database  ☐ Auth  ✔ Submit →

  Which database should the service use?

  ❯ 1. PostgreSQL
       Relational, the team already runs it
    2. SQLite
       One file, no server; fine for a single node
    3. Other: █

  Ctrl+C/Esc cancel · ↑↓ move · Enter choose · ←→ tabs
```

Once answered, the widget is erased and one line per question stays in the
conversation, printed normally so it reaches the scrollback, the screen
ledger and the remote mirror:

```
  ? Database › PostgreSQL
  ? Auth › OAuth, API key
```

## Non-goals

- Claude Code's `preview` panes and per-answer notes.
- Mouse clicks on options.

## Anti-goals

- Breaking the phone (remote) flow, where a question arrives as buttons.
- Leaving the widget's frames in the scrollback or in what Ctrl+O redraws.
- Rejecting calls written in today's schema. Small models already send
  plain string options and the hidden `what_do`/`prompt` form.

## Approaches

- **A. An inline prompt_toolkit `Application` (chosen).** prompt_toolkit is
  already a required dependency. It handles keys on POSIX and Windows,
  wide characters and redraws. The widget renders below the conversation,
  not full screen.
- **B. Hand-rolled cbreak and ANSI drawing.** No new pieces, but Windows
  keys, wrapping, CJK width and resizing would all be rebuilt by hand.
  Several times the code. Rejected.
- **C. prompt_toolkit's built-in dialogs.** Full-screen modal. No tabs, and
  no "Other" typed in place. Fails the goals. Rejected.

## Schema (toolspec `get_user_input`)

```json
{"questions": [{
  "question": "Which database should the service use?",
  "header": "Database",
  "multiSelect": false,
  "options": [{"label": "PostgreSQL", "description": "Relational, the team already runs it"},
              "SQLite"]
}]}
```

- 1-4 questions and 2-4 options each, as now. An option is either
  `{label, description}` or a plain string. `header` is optional, at most
  12 characters, and defaults to "Q1", "Q2", .... `multiSelect` defaults to
  false. An empty `options` list asks for free text only.
- The hidden legacy params `what_do`/`prompt` keep working through
  `_normalise_questions`.
- The result to the model is the same shape as today. A single question
  returns the answer itself. Several questions return the numbered
  "question -> answer" list. A multi-choice answer joins its labels with
  ", ". An "Other" answer is the text as typed.

## Where it runs, and the fallbacks

| Situation | Behaviour |
|---|---|
| Interactive terminal, main thread, prompt_toolkit importable | The new picker |
| `remote.driven()` | Today's `_ask_one` per question (phone buttons). Descriptions go into the button label as `label - description`. multiSelect is asked as free text: "numbers or answers, separated by commas" |
| stdin not a tty, prompt_toolkit missing, or the picker fails to start | Today's numbered `_ask_one`, with descriptions dimmed under each option and multiSelect taking `1,3` |

## Constraints the builder must respect

- `dispatch_tool` is synchronous and runs inside the turn's running asyncio
  loop. The `Application` must run with `run(in_thread=True)`.
- Before showing the picker, call `_set_aside_type_ahead()`, as
  `_ask_the_driver` does, so a half-typed sentence never answers it.
- Wrap the run in `hearing_ctrl_c()` and `config.speaking()`, the same as
  every other blocking question.
- Render with `erase_when_done=True`, then print the summary lines through
  `print`, which keeps the screen ledger (`screen.typed`) and the remote
  mirror right.
- Colours come from the existing palette (the `S.*` values), in
  prompt_toolkit's style form, as `app.SHELL_STYLE` already does.
- Long labels and descriptions are cut to the terminal width. The widget
  never grows taller than the terminal.

## Structure and tests

- A pure state object (questions, current tab, cursor, selections, Other
  text, review state) that takes key names and is unit-tested with key
  sequences and no terminal.
- A thin prompt_toolkit layer that maps keys to it and renders it. It is
  tested once with `create_pipe_input` and `DummyOutput`.
- A pty smoke test of the real picker on POSIX, like
  `tests/test_secret_input.py`.
- The existing `get_user_input` tests in `test_registry`, `test_subagent`,
  `test_toolspin` and `test_compat` keep passing.
- Docs: `docs/tools.md` and the CHANGELOG under Unreleased.

## Left to the builder

The exact hint-line wording, the glyphs (❯ ☐ ☒ ✔), and how a description
wraps when it does not fit on one line.
