# Background Tool Calls Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `run_cmd`, MCP, `search_web`, `get_url` or `call_api` call still running after `AUTO_BACKGROUND_SECONDS`, or when the person presses Ctrl+B, becomes a background job and the turn goes on.

**Architecture:** `background.py` gains the shared pieces: the `MOVE` event, `movable()`, a `waiting()` context that watches for Ctrl+B, `run_or_move()` for in-process calls (worker thread + `AgentJob`), and `hand_over()` for a running `run_cmd` session. Each covered handler wraps only its slow part. MCP requests learn to be cancelled (`notifications/cancelled`).

**Tech Stack:** Python stdlib threads; `termios`/`select` (POSIX) and `msvcrt` (Windows) for the key.

**Spec:** `docs/superpowers/specs/2026-12-16-background-tool-calls-design.md`

## Global Constraints

- New settings: `AUTO_BACKGROUND_SECONDS = 30` (`0` = automatic move off, Ctrl+B still works); `MCP_BACKGROUND_TIMEOUT = 3600`. Both documented in `docs/configuration.md`.
- Covered: `run_cmd` (foreground), `mcp__*`, `search_web`, `get_url`, `call_api`. Not `spawn_agent`, not file tools.
- Only when `background.movable()`: main thread, `config.SUBAGENT_DEPTH == 0`, `not config.UNATTENDED`.
- The clock starts after approval; a background call never asks anything.
- At `BACKGROUND_MAX_JOBS` running, the call stays in the foreground; Ctrl+B prints one line saying so.
- The model's text, exact: `[System] '<tool>' is still running and was moved to the background as job <id> (after <N>s|by the user). Its result arrives when it ends. read_background <id> shows progress; end_process <id> stops it. Go on with other work, or end your turn.`

## Review Focus

- The call finishes in the same instant it is moved → its result reaches the model exactly once, as the tool result or as the job's end, never both or neither (Task 2).
- Ctrl+B while an approval question is open → the key is not stolen from the question (Task 3).
- A moved MCP call's server disconnects → the job ends `failed` with the error, not hanging until `MCP_BACKGROUND_TIMEOUT` (Task 4).
- A `run_cmd` moved mid-output → the output printed before the move is in the job's output (Task 5).
- `AUTO_BACKGROUND_SECONDS = 0` and no key → MCP still fails at its own `MCP_CALL_TIMEOUT` as today (Task 2).

---

### Task 1: Settings and `movable()`

**Files:**
- Modify: `aetheris/config.py` (beside `BACKGROUND_WAKE`, and `MCP_*` at ~645)
- Modify: `aetheris/background.py`
- Modify: `docs/configuration.md`
- Test: `tests/test_tasks.py`

**Interfaces:**
- Produces: `config.AUTO_BACKGROUND_SECONDS: int = 30`, `config.MCP_BACKGROUND_TIMEOUT: int = 3600`; `background.MOVE: threading.Event`; `background.movable() -> bool`; `background.room() -> bool` (fewer than `BACKGROUND_MAX_JOBS` running).

- [ ] **Step 1: Write the failing tests** - `movable()` true on the main thread with defaults; false with `SUBAGENT_DEPTH = 1`, with `UNATTENDED = True`, and from a `threading.Thread`; `room()` false at `BACKGROUND_MAX_JOBS` running jobs (reuse the test's existing full-jobs setup).
- [ ] **Step 2: Run** `python tests/test_tasks.py` - expect FAIL.
- [ ] **Step 3: Implement** as the Interfaces say; one row each in `docs/configuration.md`.
- [ ] **Step 4: Run** `python tests/test_tasks.py` and `python tests/test_docs.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(background): add settings for moving long calls`

### Task 2: `run_or_move` for in-process calls

**Files:**
- Modify: `aetheris/background.py` (`AgentJob` docstring generalised; new `run_or_move`, `moved_text`)
- Test: `tests/test_tasks.py`

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `background.moved_text(tool: str, job_id: str, by_key: bool, seconds: int) -> str` - the exact copy in Global Constraints.
  - `background.run_or_move(tool: str, label: str, work: Callable[[threading.Event], str], limit: float) -> str` - runs `work(cancel)` in a worker thread (`contextvars.copy_context().run`); waits until it returns, `MOVE` is set, `AUTO_BACKGROUND_SECONDS` passes (when > 0), or `limit` passes. Returned → its result. Moved (and `movable()` and `room()`) → an `AgentJob(label)` is adopted, the worker's result goes to `job.finish(result, failed=result.startswith(config.TOOL_ERROR_PREFIX))`, `job.cancel` is the `cancel` event `work` got, and `moved_text(...)` is returned. `limit` passed → `cancel.set()` and `"[Error] '<tool>' timed out after <limit>s."`. A worker exception becomes `"[Error] ..."`. Not `movable()` → plain wait up to `limit`.

- [ ] **Step 1: Write the failing tests**

```python
config.AUTO_BACKGROUND_SECONDS = 1
quick = background.run_or_move("t", "t", lambda cancel: "fast", limit=10)
check("a quick call is just its result", quick == "fast")
gate = threading.Event()
said = background.run_or_move("mcp__s__slow", "slow", lambda c: (gate.wait(5), "late")[1], limit=10)
job = background.running()[-1]
check("a slow call is moved and the model told so",
      "moved to the background as job " + job.id in said and "(after 1s)" in said)
gate.set(); job.wait(5)
check("its result is the job's end, handed out once",
      [j.output() for j in background.take_finished()] == ["late"] and background.take_finished() == [])
background.MOVE.set(); config.AUTO_BACKGROUND_SECONDS = 0
said = background.run_or_move("get_url", "u", lambda c: (time.sleep(0.5), "x")[1], limit=10)
check("the key moves it at once, and says by the user", "(by the user)" in said)
config.AUTO_BACKGROUND_SECONDS = 0
said = background.run_or_move("mcp__s__t", "t", lambda c: (c.wait(5), "stopped")[1], limit=0.5)
check("with the automatic move off, the call's own limit still ends it",
      said.startswith("[Error]") and "timed out after 0.5s" in said)
```

Plus: full (`BACKGROUND_MAX_JOBS` running) → the call stays in the foreground and returns its own result; a worker that raises → `"[Error]"` result; the race - `work` returning in the same poll the move happens - yields exactly one delivery (assert `take_finished()` empty when the tool result was the real one).

- [ ] **Step 2: Run** - expect FAIL.
- [ ] **Step 3: Implement** - a lock guards the hand-off: the worker stores the result under it and either sets "done" or, if a job exists, calls `job.finish`; the waiter decides under the same lock.
- [ ] **Step 4: Run** `python tests/test_tasks.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(background): move a long in-process call to a job`

### Task 3: Ctrl+B while a call waits

**Files:**
- Modify: `aetheris/tui.py` (new `watch_move_key`; `_watch_console` untouched)
- Modify: `aetheris/background.py` (new `waiting()`; `run_or_move` waits inside it)
- Test: `tests/test_keys.py`

**Interfaces:**
- Produces:
  - `tui.watch_move_key(on_ctrl_b: Callable[[], None]) -> Callable[[], None]` - returns a stop function. A daemon thread: POSIX - termios without `ICANON`/`ECHO` (keeping `ISIG`, so Ctrl+C still interrupts), `select` 0.1 s, `os.read`; Windows - `msvcrt.kbhit`/`getwch` every 0.05 s. `"\x02"` → `on_ctrl_b()`; other text → the existing `_typed(text, lambda: None, None)` so it waits for the next prompt. Before each read it takes `_ASKING` with `blocking=False` and skips the read when it cannot (a question is on screen). Same no-op conditions as `watch_keys` (sub-agent, not main thread, stdin not a tty).
  - `background.waiting() -> ContextManager` - clears `MOVE`, starts `watch_move_key(on_key)`, stops it on exit. `on_key`: `room()` → `MOVE.set()`; else prints once `"  ↷ <BACKGROUND_MAX_JOBS> background jobs are running - this one stays"`.

- [ ] **Step 1: Write the failing tests** - drive `watch_move_key` through a pty (as `tests/test_keys.py` already does for `watch_keys`; follow its pattern): writing `"\x02"` calls `on_ctrl_b` once; writing `"hi"` lands in `tui.take_steered()`; with `tui._ASKING` held by another thread, `"\x02"` is not consumed until it is released; after `stop()` the terminal attributes equal those before. `waiting()` with jobs full prints the one line and leaves `MOVE` clear.
- [ ] **Step 2: Run** `python tests/test_keys.py` - expect FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** `python tests/test_keys.py`, `python tests/test_tasks.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(tui): Ctrl+B sends the running call to the background`

### Task 4: MCP calls move, and can be cancelled

**Files:**
- Create: `tests/fakes/slow_mcp.py` - stdio MCP server: `initialize`, `tools/list` with one tool `wait` (`seconds`), `tools/call` sleeping then returning `"waited <n>"`; appends every received message to the file named by `--log`.
- Modify: `aetheris/mcp_client.py` (`MCPServer.request`, `MCPServer.call_tool`, `call_tool`)
- Modify: `aetheris/tools.py:3293` (`handle_mcp_tool_call`)
- Modify: `docs/skills-and-mcp.md`
- Test: `tests/test_mcp_background.py` (new; add to the CI list the docs test checks)

**Interfaces:**
- Consumes: Tasks 1-3.
- Produces:
  - `MCPServer.request(method, params=None, timeout=None, cancel: threading.Event | None = None) -> dict` - waits in 0.2 s slices; `cancel` set → drops the pending id, sends `{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": mid, "reason": "Cancelled by the user"}}`, raises `MCPError("cancelled")`.
  - `MCPServer.call_tool(tool_name, arguments, cancel=None, timeout=None)` and `mcp_client.call_tool(server, tool_name, arguments, cancel=None, timeout=None) -> str` pass them through.
  - `handle_mcp_tool_call` after approval: `background.run_or_move(function_name, f"{server.name}.{tool_name}", lambda c: mcp_client.call_tool(server, tool_name, arguments, cancel=c, timeout=max(server.timeout, config.MCP_BACKGROUND_TIMEOUT)), limit=server.timeout)`.

- [ ] **Step 1: Write the failing tests** (against `slow_mcp.py`, `AUTO_BACKGROUND_SECONDS = 1`): `wait` with `seconds=0` returns `"waited 0"` directly; `seconds=3` returns the moved text and the job later ends with `"waited 3"` after more than `server.timeout` would allow when `server.timeout` is set to 2 (proves the long timeout); `background.stop(job.id)` on a `seconds=30` call makes the log contain a `notifications/cancelled` whose `requestId` equals the `tools/call` id, and the job is not running within 5 s; killing the server process mid-call ends the job with `[Error]`.
- [ ] **Step 2: Run** `python tests/test_mcp_background.py` - expect FAIL.
- [ ] **Step 3: Implement** per Interfaces; docs: a paragraph in `docs/skills-and-mcp.md` on long calls, Ctrl+B, and that a cancelled server may keep working.
- [ ] **Step 4: Run** `python tests/test_mcp_background.py`, `python tests/test_mcp_cancel.py`, `python tests/test_mcp_lazy.py`, `python tests/test_docs.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(mcp): move long MCP calls to the background`

### Task 5: `run_cmd` hands its running session over

**Files:**
- Modify: `aetheris/shell_session.py` (`read_until_idle` gains `stop`)
- Modify: `aetheris/background.py` (`Job.__init__` gains `earlier`; new `hand_over`)
- Modify: `aetheris/tools.py` (`safe_run_cmd` foreground wait)
- Modify: `docs/running-commands.md`
- Test: `tests/test_tasks.py`

**Interfaces:**
- Produces:
  - `Session.read_until_idle(idle, deadline, patience=None, stop: threading.Event | None = None)` - returns `(text, False, True)` as soon as `stop` is set.
  - `background.Job(command, session, earlier: str = "")` - `earlier` seeds its kept output.
  - `background.hand_over(command: str, session, earlier: str) -> Job` - closes the session's stdin, unregisters it from `shell_session`'s live sessions so `send_input` no longer finds it, adopts a `Job`.
  - `safe_run_cmd` foreground: `hard = now + CMD_TIMEOUT`; inside `background.waiting()` when `movable()`, wait with `deadline = min(hard, now + AUTO_BACKGROUND_SECONDS)` (no auto when 0) and `stop=background.MOVE`; timed out before `hard` (or `MOVE` set) and `room()` → `hand_over(...)` and `moved_text("run_cmd", ...)`; otherwise today's `_session_result`.

- [ ] **Step 1: Write the failing tests** (`AUTO_BACKGROUND_SECONDS = 1`, approval auto-allowed as the file's other `run_cmd` tests do): `safe_run_cmd('python -c "import time; print(\'first\', flush=True); time.sleep(3); print(\'second\')"')` returns the moved text; the job's output after it ends contains both `first` and `second`; `take_finished()` hands it out once; a command that prompts (`read x`) within the threshold is still reported as waiting for input, not moved; with `MOVE` set before the call it moves at once with `(by the user)`.
- [ ] **Step 2: Run** `python tests/test_tasks.py` - expect FAIL.
- [ ] **Step 3: Implement** per Interfaces; `docs/running-commands.md`: the automatic move, Ctrl+B (twice under tmux, whose prefix it is).
- [ ] **Step 4: Run** `python tests/test_tasks.py`, `python tests/test_interrupt.py`, `python tests/test_isolation.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(run_cmd): move a long command to the background`

### Task 6: `search_web`, `get_url`, `call_api`

**Files:**
- Modify: `aetheris/tools.py` (`handle_search_web` ~45, `handle_get_url` ~2216, `handle_call_api` ~2812)
- Modify: `docs/tools.md`, `CHANGELOG.md` Unreleased (the whole feature)
- Test: `tests/test_tasks.py`

**Interfaces:**
- Consumes: `run_or_move`.
- Each handler's network part (after its approval and checks) goes through `run_or_move(name, label, lambda c: <the fetch>, limit=<its own timeout>)`; extract the fetch into a private function where it is inline (`_fetch_url(url) -> str` for `get_url`).

- [ ] **Step 1: Write the failing tests** - with `requests.get` replaced by one that sleeps 2 s, `AUTO_BACKGROUND_SECONDS = 1`: `handle_get_url("https://example.com")` returns the moved text and the job ends with the page text; a long URL's approval prompt answered after 2 s (fake `_approval_prompt` that sleeps) still returns the page directly (the clock starts after approval).
- [ ] **Step 2: Run** - expect FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** the whole suite as CI does (`.claude/CLAUDE.md`) - every file exit 0.
- [ ] **Step 5: Commit** - `feat(tools): move long web calls to the background`

### Task 7: Drive it in the real app

- [ ] **Step 1:** Fake Ollama scripted to call `mcp__slow__wait` with `seconds: 40`, `slow_mcp.py` configured as the `slow` server, in a private tmux socket: after ~30 s the result shows the moved text, the prompt comes back, a new question is answered, and when the call ends the job's result arrives (`BACKGROUND_WAKE`). Repeat pressing Ctrl+B (twice, under tmux) at 5 s.
- [ ] **Step 2:** Windows is not available here: tell the person to check Ctrl+B in Windows Terminal.
