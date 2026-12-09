# Long output: scroll it, or pick from it

## Why

A slash command whose output is taller than the terminal scrolls its top off
the screen, and on a phone or in tmux scrolling back is awkward. `/skills`,
`/mcp` and `/plugin` already open a browsable list (`app._listing`); the rest
just print.

## Goals

- Report-only commands taller than the terminal open in a scrollable viewer:
  ↑↓ a line, PgUp/PgDn (and Space) a page, Home/End the ends, q/Esc/Enter
  closes. On close the screen is as it was before the command, plus one line:
  `/diff: 240 lines - closed`.
- `/sessions`: every saved session as an arrow list (no 15-row cap); Enter
  opens it, Esc stays. Typing letters to narrow still works where no list can
  be drawn.
- `/rewind` with no number: the prompts that can be taken back (up to
  `rewind.KEEP`, newest first) as an arrow list; Enter rewinds to before that
  one. `/rewind n` keeps working as now.
- `!command` output: the first 5 lines on screen, then
  `… N more lines · Ctrl+O shows all of it`. Ctrl+O already shows it whole.

- The completion menu: opened at a full screen it scrolls the terminal up to
  make room, and closing it (deleting the `/`) left that room as a blank band
  under the prompt. When the menu closes after having pushed the screen, the
  conversation is drawn again, as after a resize (picked over a one-line menu).

## Non-goals

- Ctrl+O's full-conversation view stays as it is.
- The model's own tool results keep their current 600-character preview.
- `/skills`, `/mcp`, `/plugin` keep their item browser.

## Constraints

- Where no picker can be shown (`tools._can_pick()` false: no tty, remote
  driver, subagent), everything prints exactly as today.
- Commands that ask a question mid-way are never captured.

## Approach (picked: option 1)

1. Viewer in an alternate screen, one summary line left behind (picked). The
   terminal's scrollback does not get the text; run the command again to see
   it again.
2. Print everything after closing - rejected: closing floods the screen again.

## Design

- `picker.page(title, text)`: a full-screen prompt_toolkit Application showing
  `text` (ANSI colours kept) with a header line and a `lines a-b / n` footer.
- At the slash-command dispatch (`_kept_output` in `app.py`), commands in
  `_KEPT_COMMANDS` plus `/system`, minus the three that already browse, have
  their output captured; taller than the terminal and pickable, it goes to
  `picker.page`, else it is written out unchanged.
- What is kept for a redraw or resume (`transcript.aside`) is the summary line
  when the viewer was used, so a resize does not flood the screen either.
- `/sessions` and `/rewind` use `picker.browse` (already in `picker.py`).

## Left to the builder

Exact header/footer wording, wrapping of long lines inside the viewer.
