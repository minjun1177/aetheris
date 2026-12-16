# Ctrl+O expands the cut blocks in place - design

## Intent

Ctrl+O exists to show what was cut: a thought, a tool call's arguments, a
tool or shell result. Today it clears the screen and draws the whole
conversation again from `transcript`, with a `◆ expanded` banner; pressed
again it puts back the rows `screen` kept. Two problems, reported on Windows:

- Everything is redrawn - the logo, MCP status lines, token lines - when only
  the cut blocks were wanted.
- Sometimes a shell result is missing after the toggle.

The person wants Ctrl+O to open only the cut blocks (thinking, tool results,
run results) and close them again, with everything else on screen staying
exactly as it was.

## Goals

- Expanded = the screen as it is, with each cut block replaced by its full
  version. Nothing else moves, disappears or is redrawn differently.
- Collapsed = the screen exactly as before expanding (as today).
- No shell or command output is lost by toggling, on any platform.

## Non-goals

- Expanding a single block chosen by the cursor (all cut blocks toggle
  together, as now).
- Expanding blocks whose rows already fell out of the ledger
  (`screen.ROWS_KEPT`).

## Approaches

| | How | Trade-off |
| :--- | :--- | :--- |
| **A. Swap rows** | Tag each cut block's rows with its transcript entry; expanding substitutes the full rendering for those rows only | Keeps the screen exact; needs blocks tagged when printed |
| B. Last turn only | Leave the screen, append the last turn in full below | Simple; no real collapse, the screen grows each time |

**Chosen: A** (the person's choice, 2026-12-16).

## Design

- **Tagging.** Where a thought, a call's arguments, a tool result or a shell
  result is printed cut (`llm_client`, `tui`, `app` for `!command` and replay),
  the rows it becomes carry a reference to its transcript entry (turn index,
  entry index) - the ledger already keeps a kind per row (`screen.block`).
  Uncut blocks need no tag.
- **Expanding.** Snapshot the ledger; build new rows where each tagged run is
  replaced by that entry drawn in full (`transcript._draw(..., full=True)`),
  rendered into rows at the current width without touching the terminal;
  `screen.restore` the result. No banner row in the content: the hint
  ("expanded - Ctrl+O collapses") goes where the prompt's hints already go.
- **Collapsing.** `screen.restore` of the snapshot, as `_collapse_transcript`
  does today, including `keep_last` and the resize rule.
- **No ledger to work from** (no recorder, or nothing tagged - a session from
  an older version replayed without tags): fall back to today's full redraw.

## The missing shell output

The collapse restores ledger rows, so anything written to the terminal past
the `Recorder` is not in them and vanishes. Not reproduced yet; the likely
path is a child process or console write reaching the terminal directly on
Windows. The builder finds the path first (reproduce, then confirm with the
ledger's rows), and fixes it so that output is recorded - not by redrawing
around it. A test asserts that a `!command`'s and a `run_cmd`'s output rows
are in the ledger.

## Constraints

- Rows keep their colour and wrapping (`screen.restore` draws them as kept).
- Mouse selection over expanded rows keeps working: the substituted rows carry
  their block kind.
- Remote mirroring: the toggle keeps writing to `remote.unmirrored_stdout()`.

## Left to the builder

- The tag's storage on ledger rows and how a run of tagged rows is found.
- Rendering a block to rows off-screen (a scratch `Ledger` fed by a
  `StringIO` is the expected shape).
- Tests: expand/collapse round trip leaves non-block rows byte-identical;
  a block's expanded rows equal its full drawing.
