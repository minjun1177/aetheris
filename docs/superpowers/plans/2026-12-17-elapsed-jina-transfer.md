# Elapsed Time, Jina Reader, Export/Import Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The tool spinner shows elapsed time and the Ctrl+B hint and comes back after an approval; a moved call's result says it runs in the background; `get_url` can read through r.jina.ai; `/export` and `/import` move a chosen part of `~/.aetheris` between machines.

**Architecture:** `toolspin` keeps the running spinner's start time and can resume it; `tui` marks moved results; `tools._fetch_url` tries jina first when `GET_URL_READER == "jina"`; a new `aetheris/transfer.py` owns the parts table, zip writing and reading; `app` wires `/export` and `/import`.

**Tech Stack:** Python stdlib (`zipfile`, `json`), `requests` (installed), `picker.checklist`.

**Spec:** `docs/superpowers/specs/2026-12-17-elapsed-jina-transfer-design.md`

## Global Constraints

- Spinner: `Running (12s)` from 1 s, `(1m 05s)` from 60 s; hint text exactly `· Ctrl+B to background`; moved footer exactly `╰─ running in background (<id>)`.
- `GET_URL_READER` values `direct` (default) / `jina`; header `X-Respond-With: markdown`; key from env `JINA_API_KEY`; any jina failure → direct fetch.
- Export file mode 0600 from creation; secrets need a warning and a second yes before any byte is written.
- Import reads only known part names and refuses entry paths with `..` or an absolute root.
- No new dependencies.

## Review Focus

- A jina reply that is 200 but empty → falls back to the direct fetch, not an empty result (Task 2).
- The person answers the first secrets question yes and the second no → no file exists afterwards (Task 4).
- A zip with `../evil` or `/etc/x` entries → nothing written outside the home (Task 5).
- Importing API keys on a machine without a keyring → keys land in `providers.json` at 0600 (Task 5).
- A spinner resumed after an approval keeps counting from the tool's start, not from zero (Task 1).

---

### Task 1: Elapsed time, the Ctrl+B hint, resume after approval, moved footer

**Files:**
- Modify: `aetheris/toolspin.py` (`_Spinner`, `running`, new `resume`)
- Modify: `aetheris/tui.py` (`_approval_prompt` calls `toolspin.resume()` before returning True; `_draw_tool_result` footer)
- Test: `tests/test_toolspin.py`, `tests/test_tasks.py` (footer)

**Interfaces:**
- Produces: `toolspin.elapsed(seconds: float) -> str` (`""` under 1 s, `"12s"`, `"1m 05s"`); `toolspin.MOVABLE: set` of tool names (`run_cmd`, `search_web`, `get_url`, `call_api`) plus any `mcp__*`; `toolspin.resume() -> None` (restarts the current spinner if a write stopped it; no-op otherwise).

- [ ] **Step 1: Failing tests** in `tests/test_toolspin.py`: `elapsed(0.5) == ""`, `elapsed(12.4) == "12s"`, `elapsed(65) == "1m 05s"`; a 1.3 s `run_cmd` under a `Terminal` draws `Running (1s)`; with `background.movable()` true, `run_cmd` and `mcp__s__t` lines contain `· Ctrl+B to background` and `read_file` does not; a body that prints at 0.4 s, calls `toolspin.resume()`, sleeps 1.3 s draws frames again after the printed line with `(1s)` or more counted from the start. In `tests/test_tasks.py`: `tui._fmt_tool_result("get_url", background.moved_text("get_url", "b9", False, 30))` prints `running in background (b9)` and not `done`.
- [ ] **Step 2: Run** `python tests/test_toolspin.py`, `python tests/test_tasks.py` - FAIL.
- [ ] **Step 3: Implement.** `_Spinner` gains `started = time.time()` and `hint: str`; `_line` puts `elapsed(...)` after the word in parentheses and the hint after the detail; `running` keeps the spinner in a module `_current` and sets the hint when `(tool in MOVABLE or tool.startswith("mcp__")) and background.movable()` (not for `run_cmd` with a truthy `background` argument); `resume` clears `stopped`, sets `drawn = False` and starts a new `run` thread when `_current` is stopped and still the active one. `_draw_tool_result`: a result starting `[Background] '` and containing `moved to the background as job ` → footer `running in background (<id>)` in `S.INFO`.
- [ ] **Step 4: Run** both files and `tests/test_stream_spin.py` - PASS.
- [ ] **Step 5: Commit** `feat(toolspin): show elapsed time and the Ctrl+B hint`

### Task 2: `get_url` through r.jina.ai

**Files:**
- Modify: `aetheris/config.py` (beside `GET_URL_QUIET_CHARS`), `aetheris/tools.py` (`_fetch_url`, new `_fetch_jina`)
- Modify: `docs/configuration.md`, `docs/tools.md` (`get_url` line)
- Test: `tests/test_tasks.py` (web section; reuse its `Page` fake and `requests.get` swap)

**Interfaces:**
- Produces: `config.GET_URL_READER = "direct"`; `tools._fetch_jina(url: str) -> str | None` (markdown, or None on any failure or an empty body).

- [ ] **Step 1: Failing tests:** with `GET_URL_READER = "jina"` and a fake `requests.get` recording calls: the request goes to `https://r.jina.ai/https://example.com/` with `X-Respond-With: markdown`; with `JINA_API_KEY` set the `Authorization` header is `Bearer <key>`, without it no such header; a jina 429 or an empty 200 body → the next call is the direct URL and its text is returned; `GET_URL_READER = "direct"` never calls jina; a URL `netguard.refusal` refuses is refused before jina is asked.
- [ ] **Step 2: Run** - FAIL.
- [ ] **Step 3: Implement** per Interfaces; `_fetch_jina` streams with `_bounded_text`, timeout 30, no redirects followed beyond requests' default for the jina host.
- [ ] **Step 4: Run** `tests/test_tasks.py`, `tests/test_docs.py`, `tests/test_settings.py` - PASS.
- [ ] **Step 5: Commit** `feat(get_url): read pages through r.jina.ai when set`

### Task 3: The parts and the export writer

**Files:**
- Create: `aetheris/transfer.py`
- Test: `tests/test_transfer.py` (new; list it in `docs/design.md`)

**Interfaces:**
- Produces:
  - `transfer.PARTS: list[Part]` - `Part(key: str, label: str, paths: tuple[str, ...], secret: bool)`; keys in spec order: `settings`, `providers`, `api_keys`, `mcp`, `mcp_tokens`, `permissions`, `hooks`, `memory`, `skills`, `commands`, `plugins`, `sessions`, `history`. `api_keys` and `mcp_tokens` are `secret`.
  - `transfer.present() -> list[Part]` - the parts that have something in this home.
  - `transfer.write(path: str, keys: list[str]) -> list[str]` - writes the zip (created 0600 via `os.open(..., 0o600)`), returns the keys written. `providers` is `providers.json` with every `api_key` and `key_store` removed; `api_keys` is `api-keys.json` `{provider: key}` from `providers.load_state()`. A `manifest.json` lists the keys and the Aetheris version.

- [ ] **Step 1: Failing tests** against a temp `AETHERIS_HOME` with each part's file made: `present()` names exactly the made parts; `write` of `["settings", "skills"]` gives a zip holding `manifest.json`, `settings.json`, `skills/...` and nothing else; the zip's mode is `0o600` (POSIX); `providers` alone carries no key text anywhere in the zip; `api_keys` carries `{"anthropic": "sk-test"}`.
- [ ] **Step 2: Run** `python tests/test_transfer.py` - FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** - PASS.
- [ ] **Step 5: Commit** `feat(transfer): write a chosen part of the home to a zip`

### Task 4: `/export` with the two-step secrets warning

**Files:**
- Modify: `aetheris/transfer.py` (new `export(ask, choose, path)`), `aetheris/app.py` (`_cmd_export`, route), `aetheris/tui.py` (`/export` in the command table)
- Test: `tests/test_transfer.py`

**Interfaces:**
- Produces: `transfer.export(ask: Callable[[str], str], choose: Callable[[list[str], list[str]], list[int] | None], path: str = "") -> str | None` - the written path, or None when nothing was written. `choose(labels, descriptions)` is `picker.checklist` in the app.

- [ ] **Step 1: Failing tests** with scripted `ask`/`choose`: no secret checked → written without any question; `api_keys` checked, answers `y`, `y` → written; answers `y`, `n` → returns None and the file does not exist; answers `n` → None, no file, the second question never asked; the warning text names "plain text" and the checked secret parts; `choose` returning None (Esc) → None, nothing asked.
- [ ] **Step 2: Run** - FAIL.
- [ ] **Step 3: Implement.** Questions: first `"⚠ This file will hold your <API keys / MCP login tokens> in plain text. Keep it private and delete it after importing. Go on? (y/N)"`, second `"Write the secrets to <path> now? (y/N)"`. `_cmd_export` passes `connect._ask` and a `picker.checklist` wrapper, prints the path written.
- [ ] **Step 4: Run** `tests/test_transfer.py`, `tests/test_commands.py`, `tests/test_docs.py` - PASS.
- [ ] **Step 5: Commit** `feat(app): /export with a two-step warning for secrets`

### Task 5: `/import`

**Files:**
- Modify: `aetheris/transfer.py` (new `read_parts(path)`, `import_(ask, choose, path)`), `aetheris/app.py`, `aetheris/tui.py`
- Modify: `docs/slash-commands.md`, `docs/setup.md` (a short "Moving to another PC"), `CHANGELOG.md`
- Test: `tests/test_transfer.py`

**Interfaces:**
- Produces: `transfer.read_parts(path: str) -> list[Part]` (the known parts the zip holds; raises `ValueError` for an unsafe entry name); `transfer.import_(ask, choose, path) -> list[str]` (keys imported).

- [ ] **Step 1: Failing tests:** a zip from Task 3 into a fresh home: chosen parts land, unchosen do not; an existing `settings.json` asks first and `n` keeps it; directories merge file by file; `api_keys` go through `providers.save_state` (with `AETHERIS_KEYRING=off` they are in `providers.json` and the file is 0600); a zip with `../evil` or `/abs` entries raises before anything is written and nothing exists outside the home; an unknown entry is ignored.
- [ ] **Step 2: Run** - FAIL.
- [ ] **Step 3: Implement** per Interfaces; after importing `settings`, `providers` or `mcp`, say that a restart applies them.
- [ ] **Step 4: Run** the whole suite as CI does - every file exit 0.
- [ ] **Step 5: Commit** `feat(app): /import a chosen part of an export`

### Task 6: Drive it in the real app

- [ ] **Step 1:** In a private tmux with the fake Ollama: a 3 s `run_cmd` shows `Running (1s)`..`(2s)` with the Ctrl+B hint; `/export` in one throwaway home with a key, through both warnings, then `/import` into a second throwaway home; the key works there (`/models` shows the provider as configured).
