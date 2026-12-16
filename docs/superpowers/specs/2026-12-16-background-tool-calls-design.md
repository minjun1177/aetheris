# Long tool calls move to the background - design

## Intent

A tool call that takes a while - an MCP tool that runs for minutes, a long
`run_cmd`, a foreground sub-agent - holds the whole session: the turn waits,
the prompt does not come back, and the person cannot ask for anything else
until it ends. MCP calls also fail outright at `MCP_CALL_TIMEOUT` (120 s).

The person wants to start such a job and keep working: give the next task
while the slow one runs, and have its result arrive when it is ready.

## Goals

- A long tool call becomes a background job without anyone deciding in
  advance that it would be long.
- The person can also send the running call to the background at once, by
  key, without waiting for the threshold.
- Covers MCP tool calls, `run_cmd`, and the other tools that can take long
  (listed below) - not only MCP.
- The result reaches the model the way a background job's end already does
  (`background.take_finished`, the note before the next request, the next
  turn, or a turn of its own under `BACKGROUND_WAKE`).

## Non-goals

- Running two foreground tool calls in parallel within one turn.
- Backgrounding instant local tools (read, write, edit, glob, grep, todo,
  ask_user). They end before any threshold and moving a file edit out of the
  turn's order would break `/undo` checkpoints.
- Server-side MCP "tasks" (the protocol's call-now-fetch-later utility). The
  client keeps the request open in a thread instead; that works with every
  server.

## Anti-goals

- A job that asks the person something from the background. A background
  call never prompts; approval happens before it starts, as now.
- Time spent at an approval prompt counting toward the threshold.
- A tool result lost because it ended while the prompt was busy.

## Approaches

| | How | Trade-off |
| :--- | :--- | :--- |
| **A. Automatic** | A call still running after `AUTO_BACKGROUND_SECONDS` becomes a job | Nobody has to predict; the threshold is a guess for every tool |
| B. The model decides | A `background` argument added to every tool | The model has to guess which calls are slow; often wrong |
| **C. A key** | Ctrl+B while a call runs sends it to the background now | Exact, but someone has to be watching |

**Chosen: A + C** (the person's choice, 2026-12-16). B is not built:
`run_cmd` and `spawn_agent` keep their existing `background` argument, which
is B for those two already.

## Design

### Which calls

`run_cmd`, MCP tool calls (`mcp__*`), `search_web`, `get_url`, `call_api`.
Everything else always runs in the foreground.

`spawn_agent` without `background` is left out (found while planning,
2026-12-16): a foreground sub-agent draws its work on the screen and asks the
person for approvals as it goes, so it cannot be moved mid-run without cutting
a question in half. `spawn_agent` with `background` already covers it.

Only the main conversation's turns move calls. A sub-agent's own calls, a
remote/channel-driven turn and a provider whose loop runs elsewhere
(`drives_turns`) keep waiting, as now.

### The clock and the key

The clock starts when the slow part starts - after approval, after argument
checks. Each covered tool marks that point (the builder chooses how; a small
shared helper that runs the slow part in a worker thread and waits on it with
a deadline is the expected shape).

While it waits, two things end the wait early:

- `AUTO_BACKGROUND_SECONDS` elapsing (new setting, default **30**; `0` turns
  the automatic move off, the key still works);
- Ctrl+B, read by `tui.watch_keys` beside Ctrl+O and Esc. Ctrl+B with no
  covered call running does nothing visible.

When `BACKGROUND_MAX_JOBS` jobs are already running, the call stays in the
foreground; Ctrl+B says so in one line.

### What the model is told

The tool's result, in place of the real one:

> `[System] '<tool>' is still running and was moved to the background as
> job b3 (after 30s | by the user). Its result arrives when it ends.
> read_background b3 shows progress; end_process b3 stops it. Go on with
> other work, or end your turn.`

On the screen it is the call's result, drawn as any result is.

### The job

- MCP and the other in-process calls: a `background.Job` subclass in the
  shape of `AgentJob` - id, state, `finish(text, failed)`, `kill()`. Its
  output is the tool's result once it has one. `kill` on an MCP job sends
  `notifications/cancelled` for the request and stops waiting; the server may
  keep working, which `/tasks` does not hide.
- An MCP call in the background waits up to `MCP_BACKGROUND_TIMEOUT` (new,
  default 3600 s) instead of `MCP_CALL_TIMEOUT`; a server's own `timeout` in
  its spec still wins when larger.
- `run_cmd`: the running `shell_session.Session` is handed to a background
  `Job` as it is - the output so far kept, the drain thread continuing - and
  its stdin closed at that moment, as a job started in the background has it.

`/tasks`, `read_background` and `end_process` serve these jobs unchanged.

## Constraints

- Stdlib only, threads as `background.py` already uses them.
- Windows console: Ctrl+B is read by `_watch_console` (msvcrt) as Ctrl+O is.
- `run_cmd`'s "waiting for input" report (output quiet for `CMD_IDLE_TIMEOUT`
  with the process alive and blocked on stdin) comes before the threshold and
  is unchanged: a command waiting for input is reported, not backgrounded.

## Left to the builder

- The exact helper that wraps a slow part and where each tool calls it.
- How the replaced result is recorded in the transcript (Ctrl+O) and session.
- The tests: a fake slow MCP server (`tests/fakes`) for the automatic move, a
  simulated Ctrl+B for the key, a `run_cmd` handover keeping earlier output.
