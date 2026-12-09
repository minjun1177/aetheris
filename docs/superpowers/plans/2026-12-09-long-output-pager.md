# Long Output Pager Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Long command output scrolls in a viewer; `/sessions` and `/rewind` are arrow lists; `!` output shows 5 lines; the completion menu leaves no blank band.

**Architecture:** A `Pager` state class and `page()` driver in `picker.py` (beside `Picker`/`browse`), hooked in at the single slash-command dispatch in `app.py`. `/sessions` and `/rewind` reuse `picker.browse`. The blank band is fixed by reusing the existing `RESIZED` redraw path.

**Tech Stack:** Python, prompt_toolkit 3 (`ANSI`, `to_formatted_text`, `split_lines`, `get_cwidth`, full-screen `Application`).

**Spec:** `docs/superpowers/specs/2026-12-09-long-output-pager-design.md`

## Global Constraints

- Where `tools._can_pick()` is false, every path prints exactly as today.
- Tests are plain scripts (`check(label, ok)`), run with the pipx venv python; exit 0 = pass.
- Code, comments, docs in English.

## Review Focus

- Output with wide (Korean) characters: wrapping must count two cells, never cut a character.
- A command that prints nothing, or fits: written unchanged, no viewer, no summary.
- Remote mirror running: the phone still gets the full text (`remote.publish`).
- Terminal resized while the viewer is open: wrap again for the new width.
- `/rewind 2` and `/sessions words` keep working as typed today.

---

### Task 1: Pager state and viewer

**Files:** Modify `aetheris/picker.py`; Test `tests/test_pager.py` (new)

**Interfaces — Produces:**
- `class Pager(text: str)`: `.press(key: str) -> None` for `up down pageup pagedown space home end q escape enter`; `.top: int`; `.done: bool`; `.rows(width) -> list[list]` (wrapped fragment lines, cached per width).
- `render_page(p: Pager, title: str, width: int, height: int) -> list` — title row, body, footer `lines a-b / n · ↑↓ PgUp/PgDn Home/End · q/Esc close`.
- `page(title: str, text: str, input=None, output=None) -> None` — full-screen `Application`, raises `RuntimeError` when it cannot be shown (as `_drive`).

- [ ] Tests: 100 lines at height 12 → `pagedown` moves `top` by body height; `end` then `down` stays at last page; `home` → 0; `q`/`escape` set `done`; a 30-cell Korean line at width 20 wraps into 2 rows, no row wider than 20 cells; footer contains `lines 1-` and `/ 100`.
- [ ] Run, see them fail; implement; run, pass. Commit `feat(ui): add a scrolling viewer for long output`.

### Task 2: Page report commands at the dispatch

**Files:** Modify `aetheris/app.py` (beside `_kept_output`); Test `tests/test_pager.py`

**Interfaces — Consumes:** `picker.page`. **Produces:** `_PAGED_COMMANDS = _KEPT_COMMANDS | {"/system"} - {"/skills", "/mcp", "/plugin", "/plugins"}`, `_paged_output(cmd)` context manager, used inside `_kept_output` so the kept aside is the summary.

- [ ] Tests (patch `tools._can_pick`, `tui.th`, `picker.page`): 40-line output at th 20 → `page` called once with the full text, stdout gets `  /help: 40 lines - closed`-style line only; 5-line output → written unchanged, `page` not called; `_can_pick` false → unchanged; `/skills` not captured; `page` raising `RuntimeError` → full text written.
- [ ] Implement; when `remote.running()`, `remote.publish(text)` before paging. Pass. Commit `feat(ui): open long command output in the viewer`.

### Task 3: `/sessions` as an arrow list

**Files:** Modify `aetheris/picker.py` (`browse(..., enter: str = "shows one in full")`), `aetheris/app.py` `_pick_session`; Test `tests/test_pager.py`

- [ ] Tests: with `_can_pick` true and `picker.browse` patched to return 17, `_pick_session` returns the 18th session's id of 20 (no 15 cap); returning None → `""`; `_can_pick` false → old numbered prompt path (patched `connect._ask`).
- [ ] Implement (query given → filter first, as today). Commit `feat(sessions): pick a saved session with the arrows`.

### Task 4: `/rewind` as an arrow list

**Files:** Modify `aetheris/rewind.py` (`prompts() -> list[str]`, newest first), `aetheris/app.py` `_rewind`; Test `tests/test_rewind.py`

- [ ] Tests: after 3 `mark`s, `prompts()` is newest-first; `/rewind` with no arg, `_can_pick` true, browse returning 1 → rewinds 2 turns; browse None → nothing taken back; `/rewind 2` unchanged; one point available and no arg → rewinds 1 without a list.
- [ ] Implement. Commit `feat(rewind): choose the prompt to go back to`.

### Task 5: `!` output, first 5 lines

**Files:** Modify `aetheris/tui.py` `_fmt_tool_result(name, result, max_lines=None)`, `aetheris/app.py` shell path passes `max_lines=5`; Test `tests/test_pager.py`

- [ ] Tests: 12-line result, `max_lines=5` → 5 body rows and `… 7 more lines · Ctrl+O shows all of it`; 3 lines → no footer; default call unchanged (600-char rule).
- [ ] Implement. Commit `feat(shell): show the first lines of ! output`.

### Task 6: No blank band after the completion menu

**Files:** Modify `aetheris/promptkeys.py` (`pushed(app) -> bool`: peak height > room at open), `aetheris/app.py` (`_close_menu_when_unwanted` sets a flag when pushed; `_typed_or_remote` gets a contestant that returns `RESIZED`); Test `tests/test_pager.py`

- [ ] Tests: `pushed` with a fake renderer (room 3, heights 3 then 10) → True; room 12 → False; flag set only when the menu closes and `pushed` is true.
- [ ] Implement. Commit `fix(prompt): redraw when the menu pushed the screen up`.

### Task 7: Docs and the real app

- [ ] `docs/slash-commands.md` (`/sessions`, `/rewind`, viewer keys), `CHANGELOG.md` Unreleased, `ARCHITECTURE.md` test row for `test_pager.py`.
- [ ] Full suite; then tmux + fake Ollama: `/help all` opens the viewer and leaves one line; `/sessions`, `/rewind` lists; `!seq 20` shows 5 lines; `/` then Backspace at a full screen leaves no band. Commit `docs: describe the viewer, /sessions and /rewind lists`.
