# Ctrl+O In Place Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ctrl+O swaps only the cut blocks (thinking, cut call arguments, cut tool and shell results) for their full form, leaving every other row on screen as it was; and no shell output is lost by toggling.

**Architecture:** Ledger rows gain a `ref` naming the transcript entry they show. Where a block is printed cut, its rows are tagged. Expanding builds new rows from a snapshot - tagged runs replaced by the entry drawn in full off-screen - and `screen.restore`s them; collapsing restores the snapshot as today.

**Tech Stack:** Python stdlib; the existing `screen`, `transcript`, `tui`, `llm_client`, `app` modules.

**Spec:** `docs/superpowers/specs/2026-12-16-ctrl-o-in-place-design.md`

## Global Constraints

- Rows outside a tagged run are byte-identical after expand (`Row.raw`, `kind`, `soft`, `glue`).
- Uncut blocks are never tagged and never change.
- No banner row is added to the content; the hint lives in the prompt toolbar.
- Nothing tagged on screen (old session, rows scrolled out of `ROWS_KEPT`) → today's full redraw.

## Review Focus

- Output with `\r\n` line ends (Windows commands) → every line kept in the ledger, so collapse shows it (Task 1).
- A turn trimmed from the transcript (`_dropped`) whose rows are still on screen → its runs left as they are, no crash (Task 3).
- Expand, then the window is resized → today's resize rule still applies (existing test, Task 4).
- A `!command`'s output: expanded once, not with a second `$ command` header (Task 3).
- Mouse selection over expanded rows keeps block kinds (`thinking`) (Task 3).

---

### Task 1: The ledger keeps a row ended by `\r\n`

Root cause of "shell output gone after Ctrl+O" on Windows: `Ledger.feed` empties the row on `\r`, so `foo\r\n` is recorded as a blank row; the terminal shows `foo`; collapsing restores the blank. (`print` sends `foo\r` and `\n` as separate writes.)

**Files:**
- Modify: `aetheris/screen.py` (`Ledger.__init__`, `Ledger.feed`)
- Test: `tests/test_select.py`

**Interfaces:**
- Produces: nothing new; behaviour only.

- [ ] **Step 1: Write the failing tests**

```python
ledger = screen.Ledger()
ledger.feed("  │  foo\r"); ledger.feed("\n"); ledger.feed("  │  bar\r\n")
check("a row ended by CR LF keeps its text, across writes too",
      [r.plain for r in ledger.rows] == ["  │  foo", "  │  bar"])
ledger = screen.Ledger()
ledger.feed("  ⠋ working\r\033[K  done\n")
check("CR then more text still draws over the row", [r.plain for r in ledger.rows] == ["  done"])
```

- [ ] **Step 2: Run** `python tests/test_select.py` - expect FAIL on the first check.
- [ ] **Step 3: Implement** - on `\r` keep `(raw, used, opened)` as `self._before_cr` and empty the row as now; on `\n` with `_before_cr` set, put it back before `_end_row`; any other piece clears `_before_cr`. A `\r` pending across `feed` calls must survive (it is instance state).
- [ ] **Step 4: Run** `python tests/test_select.py` and `python tests/test_transcript.py` - expect PASS.
- [ ] **Step 5: Commit** - `fix(screen): keep rows ended by CR LF in the ledger`

### Task 2: Rows carry the entry they show

**Files:**
- Modify: `aetheris/screen.py` (`Row`, new `tag`, new `rows_of`)
- Modify: `aetheris/transcript.py` (`_add`, `thought`, `call`, `result`, `shell` return a ref; new `is_cut`)
- Test: `tests/test_transcript.py`

**Interfaces:**
- Produces:
  - `screen.Row(raw, kind, soft, glue, ref=None)` - `ref` slot, default `None`.
  - `screen.tag(start: int, ref: tuple) -> None` - sets `ref` on rows printed since `start` (a `screen.written()` mark); rows no longer on record are skipped.
  - `screen.rows_of(draw: Callable[[], None]) -> list[Row]` - runs `draw` with `sys.stdout` a `Recorder` over a `StringIO` and the module's `ledger` swapped for a fresh one; returns that ledger's rows; restores both.
  - `transcript._add(...) -> tuple | None` - `(_dropped + len(_turns) - 1, entry_index)`, `None` while paused. `thought`, `call`, `result`, `shell` return it.
  - `transcript.is_cut(kind: str, name: str, body) -> bool` - thinking: `not config.SHOW_THINKING`; call: any value over 120 chars, or `name in tui._DIFFED` with a key in `tui._DIFFED_KEYS`; result: `len(body) > 600`; shell: more than `tui.SHELL_LINES` lines or over `SHELL_LINES * 400` chars.

- [ ] **Step 1: Write the failing tests**

```python
transcript.reset(); transcript.start("q")
ref = transcript.result("run_cmd", "x" * 700)
check("an entry's ref is (turn, index)", ref == (0, 0))
with transcript.paused():
    check("paused records nothing and gives no ref", transcript.result("a", "b") is None)
check("cut is decided as the formatters cut", transcript.is_cut("result", "r", "x" * 601)
      and not transcript.is_cut("result", "r", "short")
      and transcript.is_cut("shell", "ls", "\n".join(["l"] * 6)))
screen.ledger.rows.clear(); mark = screen.written()
screen.ledger.feed("a\nb\n"); screen.tag(mark, (0, 0))
check("tag marks the rows printed since the mark",
      [r.ref for r in screen.ledger.rows] == [(0, 0), (0, 0)])
rows = screen.rows_of(lambda: print("off screen"))
check("rows_of renders without touching the ledger",
      [r.plain for r in rows] == ["off screen"] and len(screen.ledger.rows) == 2)
```

- [ ] **Step 2: Run** `python tests/test_transcript.py` - expect FAIL.
- [ ] **Step 3: Implement** as the Interfaces say. `restore` and `replace` already copy `Row` objects, so `ref` travels with them.
- [ ] **Step 4: Run** `python tests/test_transcript.py` and `python tests/test_select.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(transcript): record which entry each screen row shows`

### Task 3: Tag cut blocks where they are printed; expand by swapping rows

**Files:**
- Modify: `aetheris/tui.py` (`_fmt_tool_call`, `_fmt_tool_result` gain `ref=None`)
- Modify: `aetheris/transcript.py` (`_draw` passes the entry's ref; new `full_rows`, `expand`)
- Modify: `aetheris/llm_client.py` (after `transcript.thought(...)` at ~533: tag the note rows `shown["at"]`.. when the thought was folded)
- Modify: `aetheris/app.py` (`!command` at ~4846 and `_replay_messages` pass `transcript.shell(...)`'s ref to `_fmt_tool_result`)
- Test: `tests/test_transcript.py`

**Interfaces:**
- Consumes: Task 2.
- Produces:
  - `tui._fmt_tool_call(name, arguments, ref=None)`, `tui._fmt_tool_result(name, result, max_lines=None, ref=None)` - `ref` defaults to what `transcript.call`/`result` returned; the rows they print are tagged when `ref` and `transcript.is_cut(...)`.
  - `transcript.full_rows(ref: tuple) -> list[Row] | None` - the entry drawn by `_draw(kind, name, body, full=True)` through `screen.rows_of`, without the `$ command` header for `shell` (the live screen printed it above the tagged run); `None` when the turn was dropped.
  - `transcript.expand(rows: list[Row]) -> list[Row] | None` - each maximal run of consecutive rows with the same non-`None` ref replaced by `full_rows(ref)` (kept as is when that is `None`); `None` when no row has a ref.

- [ ] **Step 1: Write the failing tests** (live path: print through the real formatters into `screen.ledger`):

```python
transcript.reset(); screen.ledger.rows.clear(); transcript.start("q")
screen.ledger.feed("  LOGO\n  ─ tokens: 10 in\n")
printed(tui._fmt_tool_call, "read_file", {"filepath": "p" * 300})
printed(tui._fmt_tool_result, "run_cmd", "y" * 700 + "THE END")
printed(tui._fmt_tool_result, "read_file", "short")
before = screen.snapshot()
after = transcript.expand(before)
untagged = lambda rows: [(r.raw, r.kind) for r in rows if r.ref is None]
check("rows outside cut blocks are unchanged", untagged(after) == untagged(before))
check("the cut result is whole", any("THE END" in r.plain for r in after))
check("the cut argument is whole", any("p" * 200 in r.plain.replace(" ", "") for r in after))
check("an uncut result is untouched and untagged",
      [r.raw for r in before if "short" in r.plain] == [r.raw for r in after if "short" in r.plain])
check("nothing tagged: expand says so", transcript.expand([screen.Row("x", "", False, None)]) is None)
ref = transcript.shell("ls", "\n".join(f"line {i}" for i in range(9)))
with transcript.paused():
    printed(tui._fmt_tool_result, "ls", "\n".join(f"line {i}" for i in range(9)), tui.SHELL_LINES, ref)
check("a shell result expands once, with no second $ header",
      sum("$ " in r.plain for r in transcript.expand(screen.snapshot())) == 0
      and any("line 8" in r.plain for r in transcript.expand(screen.snapshot())))
```

Plus: a folded thought's note line (`transcript.thought_note`) printed by `transcript._draw("thinking", ..., full=False)` expands to rows with `kind == "thinking"`; a ref whose turn was dropped (`transcript._dropped` raised past it) leaves its run unchanged.

- [ ] **Step 2: Run** `python tests/test_transcript.py` - expect FAIL.
- [ ] **Step 3: Implement** per Interfaces. Tagging: take `screen.written()` before printing, `screen.tag(mark, ref)` after, only when cut. In `llm_client`, tag `shown["at"]` once `transcript.thought` has returned a ref and `shown` holds a folded note.
- [ ] **Step 4: Run** `python tests/test_transcript.py`, `python tests/test_stream_spin.py`, `python tests/test_resume.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(transcript): expand only the cut blocks, in place`

### Task 4: Ctrl+O uses it

**Files:**
- Modify: `aetheris/app.py` (`_toggle_transcript`, `_toolbar`)
- Modify: `aetheris/transcript.py` module docstring; `docs/features.md` (or wherever Ctrl+O is documented - grep `Ctrl+O` in `docs/`); `CHANGELOG.md` Unreleased
- Test: `tests/test_transcript.py` ("collapsing puts the screen back" section)

**Interfaces:**
- Consumes: `transcript.expand`.

- [ ] **Step 1: Write the failing tests** - extend the existing `press()` section: the live screen fed with `LOGO`, a token line, and a cut tool result printed through `tui._fmt_tool_result`:

```python
expanded_view = press()
check("expanding keeps the logo and token lines, and opens the cut result",
      "LOGO" in expanded_view and "─ tokens: 10 in" in expanded_view
      and "THE END" in expanded_view and "◆ expanded" not in expanded_view)
check("the toolbar says it is expanded", "Ctrl+O collapses" in app._toolbar())
collapsed_view = press()
check("collapsing gives back exactly the rows from before",
      [row.raw for row in screen.ledger.rows] == on_screen)
check("the toolbar no longer says so", "Ctrl+O collapses" not in app._toolbar())
```

Keep the existing round-trip, `_leave_expanded` and resize checks passing; the old "first press draws it expanded" check now runs against a screen with nothing tagged (fallback path) and keeps its assertions.

- [ ] **Step 2: Run** - expect FAIL.
- [ ] **Step 3: Implement** - expanding: `_before_expanding = screen.snapshot()`; `rows = transcript.expand(_before_expanding)`; `None` → today's `_clear_screen()` + `transcript.show(full=True)`; else `screen.restore(rows, screen.beneath(sys.stdout))`. `_toolbar` appends `"  ◆ expanded · Ctrl+O collapses"` (muted) while `transcript.expanded`.
- [ ] **Step 4: Run** the whole suite as CI does (see `.claude/CLAUDE.md`: throwaway `HOME`, `AETHERIS_KEYRING=off`, stdin `/dev/null`, each `tests/test_*.py`) - all exit 0.
- [ ] **Step 5: Commit** - `feat(app): Ctrl+O opens the cut blocks without redrawing the screen`

### Task 5: Drive it in the real app

- [ ] **Step 1:** With `tests/fakes/fake_ollama.py` scripted to call `run_cmd` with a long output and to think, run the app in a private tmux socket (`.claude/CLAUDE.md`), press Ctrl+O twice; `tmux capture-pane` before, expanded, after: logo/token rows unchanged, result opened, collapsed equal to before. Also `!printf 'a\r\nb\r\n'` then Ctrl+O twice: `a` and `b` still shown.
- [ ] **Step 2:** Windows is not available here: tell the person what to check there (the `!dir` case).
