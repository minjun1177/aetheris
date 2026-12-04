# Terminal Extras Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add vim input mode, clipboard image paste, `/doctor`, and a Claude Code compatible status line command.

**Architecture:** Each feature is a small module or setting hooked into the existing prompt (`app.py` `PromptSession`, `promptkeys.bindings`) and command table (`app.py` command dispatch list + `tui.py` help table). Settings are plain upper-case globals in `config.py`, which `/set` and `settings.json` pick up automatically.

**Tech Stack:** Python 3.10-3.14, prompt_toolkit (already a dependency), stdlib `subprocess`/`json`/`threading`.

**Spec:** `docs/superpowers/specs/2026-12-04-claude-code-compat-and-sandbox-design.md` (sections 1-4). This is plan 1 of 5; hooks, agents, plugins and sandbox get their own plans.

## Global Constraints

- No new runtime dependencies.
- Python 3.10-3.14; Linux, macOS, Windows CI stay green.
- Tests are standalone scripts in `tests/` using the local `check(label, ok, extra)` pattern, set `AETHERIS_HOME` to a temp dir before importing `aetheris`, exit 1 on failure. Run with `python tests/<file>.py`.
- Small-model prompts are not changed by this plan.
- `tests/test_durability.py` and `tests/test_images.py` already fail on this machine (they read the real home) - not this plan's to fix.
- Commit messages: Conventional Commits, English, no Claude attribution trailers.

## Review Focus

- Ctrl+V with **no image** in the clipboard must paste text exactly as before (never swallow the key).
- Ctrl+V over **SSH / no display** must not hang or raise; one note, then normal paste.
- A status line command that **hangs or prints garbage** (ANSI, many lines, non-UTF-8) must not freeze or break the prompt.
- **Vim mode on** must keep Shift+Tab, Ctrl+O, Ctrl+C, bracketed paste and the `@`/`/` menus working in insert mode.
- `/doctor` with **no network / provider down** must finish within its timeouts and report FAIL, not raise.

---

### Task 1: Vim input mode

**Files:**
- Modify: `aetheris/config.py` (new setting near `MOUSE_SELECT`, ~line 382)
- Modify: `aetheris/app.py:3773-3800` (`PromptSession(...)`)
- Modify: `aetheris/modes.py:96` (`status_line`)
- Test: `tests/test_vim_mode.py`

**Interfaces:**
- Produces: `config.VIM_MODE: bool = False`; `modes.status_line()` prefixes `-- INSERT -- ` / `-- NORMAL -- ` when `VIM_MODE` is on.

- [ ] **Step 1: Write the failing test** `tests/test_vim_mode.py`

```python
check("VIM_MODE is a /set switch defaulting off",
      "VIM_MODE" in config.settable() and config.VIM_MODE is False)
config.VIM_MODE = True
# with a PromptSession built by app._prompt_session() over create_pipe_input():
# send "abc", Escape, "0", "x", "\r" -> result == "bc"
check("normal-mode x deletes under the cursor", result == "bc", repr(result))
# send "\x1b[Z" (Shift+Tab) in insert mode -> modes.current() advanced one step
check("shift+tab still cycles the mode in insert mode", moved)
check("toolbar names the vi state", "INSERT" in modes.status_line())
```

- [ ] **Step 2: Run it**: `python tests/test_vim_mode.py` → FAIL (`VIM_MODE` missing / `_prompt_session` missing).

- [ ] **Step 3: Implement**
  - `VIM_MODE = False` in `config.py` with a comment on what it does.
  - Extract the `PromptSession(...)` construction at `app.py:3773` into `def _prompt_session(input=None, output=None) -> PromptSession` (same arguments, so the test can build the real one), and pass `vi_mode=config.Condition(lambda: config.VIM_MODE)`. prompt_toolkit's `vi_mode` accepts a filter, so `/set VIM_MODE` applies without a restart.
  - `modes.status_line()`: when `config.VIM_MODE`, read `get_app().vi_state.input_mode` (`InputMode.NAVIGATION` → NORMAL, else INSERT) inside a `try` (no app running → no prefix).

- [ ] **Step 4: Run** `python tests/test_vim_mode.py` and `python tests/test_modes.py tests/test_select.py` → all pass.

- [ ] **Step 5: Document** one row in `docs/configuration.md` settings table: `VIM_MODE | off | Vi keys in the prompt (Esc for normal mode)`.

- [ ] **Step 6: Commit** `feat(prompt): add vim input mode`

---

### Task 2: Clipboard image paste

**Files:**
- Create: `aetheris/clipimage.py`
- Modify: `aetheris/promptkeys.py:610` (`bindings`)
- Test: `tests/test_clipimage.py`

**Interfaces:**
- Produces:
  - `clipimage.readers() -> list[list[str]]` - argv candidates for this OS, in order (table below), only those whose program `shutil.which` finds.
  - `clipimage.grab(directory: str, runner=subprocess.run) -> str` - path of a new PNG, or `""` when no reader, no image, or the reader failed/timed out (timeout 3 s). Never raises.
  - `promptkeys.image_label(path: str) -> str` - registers `[Image #N]` in `_pastes` mapping to `@"<path>"`, so `expand_pastes` turns it into a mention and `mentions` attaches it as an image.

| OS | argv (stdout = PNG bytes unless noted) |
| --- | --- |
| Windows | `powershell -NoProfile -Command <script>`: `Get-Clipboard -Format Image` → `.Save(<path>, Png)`; prints nothing |
| macOS | `pngpaste -` ; else `osascript -e 'the clipboard as «class PNGf»'` (hex output, decode) |
| Linux, `WAYLAND_DISPLAY` set | `wl-paste --no-newline --type image/png` |
| Linux, `DISPLAY` set | `xclip -selection clipboard -t image/png -o` |

A result counts as an image only if `images.media_type(path) == "image/png"`.

- [ ] **Step 1: Write the failing tests** `tests/test_clipimage.py`

```python
# fake runner returning PNG magic bytes on stdout
path = clipimage.grab(tmp, runner=fake_png)
check("png from the reader is saved", path.endswith(".png") and images.is_image(path))
check("no image -> empty", clipimage.grab(tmp, runner=fake_empty) == "")
check("reader timing out -> empty", clipimage.grab(tmp, runner=fake_timeout) == "")
os.environ.pop("DISPLAY", None); os.environ.pop("WAYLAND_DISPLAY", None)
check("linux without a display has no readers", sys.platform != "linux" or clipimage.readers() == [])
label = promptkeys.image_label(path)
check("label is [Image #1]", label == "[Image #1]")
check("label expands to a mention", promptkeys.expand_pastes(f"see {label}") == f'see @"{path}"')
check("mentions attach it as a picture", mentions.expand(f'see @"{path}"')[2] == [path])
```

(Use the real name of the expansion function in `mentions.py` at line ~120; the test asserts its third return value is the picture list.)

- [ ] **Step 2: Run** `python tests/test_clipimage.py` → FAIL (module missing).

- [ ] **Step 3: Implement `clipimage.py`** with `readers()` and `grab()`; the PNG goes to `paths.state("clipboard")` as `clip-<timestamp>.png`, created with `paths.ensure_home()` first.

- [ ] **Step 4: Bind the key** in `promptkeys.bindings`: `c-v` (and `escape v` for Windows Terminal, where Ctrl+V is the terminal's paste). Handler: `path = clipimage.grab(dir)`; if `path` → insert `image_label(path)`; else if `clipimage.readers() == []` → `say("nothing here can reach the clipboard", NOTE_SECONDS)` once per run; then fall through to the default behaviour for the key (for `c-v`: prompt_toolkit's quoted-insert is not wanted - do nothing more). Run `grab` via `run_in_terminal`-free thread (`asyncio.get_running_loop().run_in_executor`) so a slow reader never blocks redraw.

- [ ] **Step 5: Run** `python tests/test_clipimage.py tests/test_mentions.py tests/test_select.py tests/test_picker.py` → pass.

- [ ] **Step 6: Document** in `docs/features.md` under Images: Ctrl+V / Alt+V pastes a clipboard image as `[Image #N]`; needs a local display (not over SSH).

- [ ] **Step 7: Commit** `feat(prompt): paste clipboard images with ctrl+v`

---

### Task 3: `/doctor`

**Files:**
- Create: `aetheris/doctor.py`
- Modify: `aetheris/app.py` (command table ~line 3662; handler next to `_cmd_artifacts`)
- Modify: `aetheris/tui.py:214` area (help row)
- Test: `tests/test_doctor.py`

**Interfaces:**
- Produces:
  - `doctor.Line = namedtuple("Line", "status name detail fix")`, `status` in `("ok", "warn", "fail")`.
  - `doctor.checks(probe_provider: bool = True) -> list[Line]` - never raises; a check that throws becomes a `fail` line with the exception text.
  - `doctor.render(lines) -> str`.
- Later plans append checks by adding functions to `doctor.CHECKS: list[Callable[[], list[Line]]]` (hooks, agents, plugins, sandbox).

Checks in this plan (each one function in `CHECKS`):
1. Python version and `update.how_installed()`.
2. Version vs PyPI via the cached daily check in `update` (no request when checked today; else `update.latest(timeout=3)`).
3. Provider: `providers.current()` name/model; when `probe_provider`, one listing/ping with 5 s timeout - reuse what `connect.show_status` calls.
4. Config errors: `hooks.errors`, `permissions` load errors, `mcp_client` config errors, `config.load_saved_settings` skipped names, commands/skills parse errors.
5. Untrusted project configs: `hooks.untrusted`, `mcp_client.untrusted`.
6. MCP servers started / failed (`mcp_client.status_summary()`).
7. External tools: `git`, `rg` via `shutil.which` (warn when missing, with the install hint).
8. Clipboard reader: `clipimage.readers()` empty → warn "no clipboard here (SSH or no display)".
9. Terminal: `sys.stdout.isatty()`, `shutil.get_terminal_size()`.

- [ ] **Step 1: Write the failing test** `tests/test_doctor.py`

```python
lines = doctor.checks(probe_provider=False)
check("every line has a known status", all(l.status in ("ok", "warn", "fail") for l in lines))
doctor.CHECKS.append(lambda: 1 / 0)
lines = doctor.checks(probe_provider=False)
check("a broken check is a fail line, not a crash", any(l.status == "fail" and "ZeroDivision" in l.detail for l in lines))
doctor.CHECKS.pop()
check("render shows a fix for warn/fail", all(l.fix in doctor.render(lines) for l in lines if l.status != "ok" and l.fix))
# shutil.which patched to return None for "git"
check("missing git is reported", any(l.name == "git" and l.status != "ok" for l in lines_without_git))
```

- [ ] **Step 2: Run** → FAIL (module missing).

- [ ] **Step 3: Implement `doctor.py`**, the `/doctor` handler (prints `render(checks())`), its dispatch entry, and the help row `("/doctor", "Check the install, provider, config files and tools, and say how to fix what is wrong")`.

- [ ] **Step 4: Run** `python tests/test_doctor.py tests/test_docs.py tests/test_registry.py` → pass (`test_docs`/`test_registry` check the help table and docs agree; add `/doctor` to `docs/slash-commands.md`).

- [ ] **Step 5: Commit** `feat(doctor): add /doctor health check`

---

### Task 4: Status line command

**Files:**
- Create: `aetheris/statusline.py`
- Modify: `aetheris/config.py` (two settings)
- Modify: `aetheris/app.py` (`bottom_toolbar` in `_prompt_session`; call `statusline.refresh` after each turn and on `/model`, `/mode`, `/connect`)
- Modify: `aetheris/doctor.py` (one check)
- Test: `tests/test_statusline.py`

**Interfaces:**
- Consumes: `doctor.CHECKS`, `doctor.Line` (Task 3); `_prompt_session` (Task 1).
- Produces:
  - `config.STATUS_LINE_COMMAND: str = ""`, `config.CLAUDE_COMPAT: bool = True` (later plans reuse `CLAUDE_COMPAT`).
  - `statusline.command() -> str` - `STATUS_LINE_COMMAND`, else, when `CLAUDE_COMPAT`, `statusLine.command` from `~/.claude/settings.json` when its `type` is `"command"`; else `""`. Project-level `.claude/settings.json` is not read in this plan (it needs the trust wiring from the hooks plan).
  - `statusline.payload(info: dict) -> dict` with keys `hook_event_name: "Status"`, `session_id`, `cwd`, `model: {id, display_name}`, `workspace: {current_dir, project_dir}`, `context: {used_tokens, window}`, `mode`, `version`.
  - `statusline.run(command: str, payload: dict, timeout: float = 2.0) -> str` - first stdout line, ANSI kept, control chars other than SGR removed, cut to terminal width; `""` on timeout/non-zero/undecodable output. Never raises.
  - `statusline.current() -> str` - cached line; if older than 0.3 s and no run in flight, starts one daemon thread that updates the cache and calls `get_app().invalidate()`.
  - `statusline.refresh(info: dict) -> None` - stores `info`, forces the next `current()` to run.
  - `statusline.last_error: str` - first failure, for `/doctor`.

- [ ] **Step 1: Write the failing test** `tests/test_statusline.py`

```python
cmd = f'{sys.executable} -c "import sys,json; d=json.load(sys.stdin); print(d[\'model\'][\'id\'] + \'|\' + d[\'mode\'])"'
line = statusline.run(cmd, statusline.payload({"model": "m1", "mode": "plan", "cwd": "/x"}))
check("command sees the payload", line == "m1|plan", repr(line))
check("only the first line", statusline.run(f'{sys.executable} -c "print(1); print(2)"', {}) == "1")
check("timeout -> empty, fast", statusline.run(f'{sys.executable} -c "import time; time.sleep(5)"', {}, timeout=0.5) == "")
check("non-zero -> empty", statusline.run(f'{sys.executable} -c "import sys; sys.exit(3)"', {}) == "")
check("cursor-moving escapes stripped", "\x1b[2J" not in statusline.run(f'{sys.executable} -c "print(chr(27)+\'[2Jx\')"', {}))
# fake ~/.claude/settings.json under a temp HOME with {"statusLine": {"type": "command", "command": "echo hi"}}
check("claude code statusLine is used when ours is empty", statusline.command() == "echo hi")
config.CLAUDE_COMPAT = False
check("and not when compat is off", statusline.command() == "")
```

- [ ] **Step 2: Run** → FAIL.

- [ ] **Step 3: Implement `statusline.py`** and the settings. Run the command with `shell=True`, `providers.child_environment()` (no API keys), stdin = JSON payload, `cwd=os.getcwd()`.

- [ ] **Step 4: Wire it**: `bottom_toolbar` becomes `statusline.current()` + `"\n"` + `modes.status_line()` when `current()` is non-empty, else `modes.status_line()` alone. Call `statusline.refresh(info)` where the main loop finishes a turn and in the `/model`, `/mode`, `/connect` handlers; `info` built from `providers.current()` (`.name`, `.model()`), the session id, `os.getcwd()`, `modes.current()`, and the context numbers `/context` shows.

- [ ] **Step 5: Doctor check**: configured command → ok with the command; `last_error` → warn with it.

- [ ] **Step 6: Run** `python tests/test_statusline.py tests/test_doctor.py tests/test_modes.py tests/test_settings.py` → pass.

- [ ] **Step 7: Document** `STATUS_LINE_COMMAND` and `CLAUDE_COMPAT` in `docs/configuration.md`, with the payload keys.

- [ ] **Step 8: Commit** `feat(prompt): run a status line command above the mode line`

---

### Task 5: Full sweep

- [ ] Run every test script: `for t in tests/*.py; do python "$t" >/dev/null 2>&1 || echo "FAIL $t"; done` → only the two known pre-existing failures (`test_durability.py`, `test_images.py`); confirm they fail the same way on the base commit if in doubt.
- [ ] Run the lint the CI runs (`.github/workflows/ci.yml` lint job) → clean.
- [ ] Add the four features to `CHANGELOG.md` under Unreleased.
- [ ] Commit `docs: note terminal extras in the changelog`
