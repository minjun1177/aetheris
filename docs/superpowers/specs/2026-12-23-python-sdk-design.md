# Python SDK: `run()` and `stream()` - design

Date: 2026-12-23. Status: approach settled in conversation, design awaiting
approval. Items marked **(call)** were decided by the author, not the user.

## Intent

A Python program should be able to give Aetheris a job and get the answer
back. Today the library exports an MCP client and a shell session; running
the agent from code means spawning `aetheris -p` and parsing its output by
hand. The SDK does that part, correctly, including the parts that are easy to
get wrong: stopping a run, a run that fails before it starts, Korean on a
Windows pipe.

```python
import aetheris

result = aetheris.run("Fix the failing test", cwd="proj", allowed_tools=["Edit", "Bash(pytest *)"])
print(result.text)

with aetheris.stream("Explain this repo", cwd="proj") as run:
    for event in run:
        if event["type"] == "text":
            print(event["text"], end="", flush=True)
print(run.result.session)
```

## Goals

* `run()` waits and returns the result; `stream()` hands over events as they
  happen. Same arguments, same run underneath.
* A failed run always raises. It cannot be mistaken for an empty answer.
* Leaving the `with` block, a timeout, or Ctrl+C ends the run **and the
  commands it started**.
* Several runs at once from one program, on threads.
* `import aetheris` still loads nothing; `aetheris.sdk` does not import
  `config` or any other part of the harness into the caller's process.

## Non-goals (first version)

* Approving a tool call from a callback. Needs a two-way protocol; the same
  protocol an editor integration (ACP) would need, so design them together.
* Python functions as tools. An MCP server in `.mcp.json` does this today.
* `async` versions. `await asyncio.to_thread(aetheris.run, ...)` works.
* Clients in other languages. They can read the same documented JSON lines.
* An `env=` argument, a "continue the last session" argument, a client class.

## Anti-goals (failure even if it "works")

* The SDK allows something the command line would refuse. No approval is
  given unless the caller passes `auto_allow` or a rule. Neither the terms of
  use nor a project's untrusted config is accepted on the person's behalf.
* A file in the project directory runs as code because the SDK started there.
* A program that was killed leaves an agent editing files.

## Approaches

1. **A subprocess per run, over `-p --output-format stream-json` (chosen).**
   Isolated, runs side by side, and the wire format exists. Costs one start
   per run: 0.73 s for a whole run against a scripted model on this Pi.
2. **In-process, calling `run_headless()`.** No start cost, but settings, the
   event listener, the call log and `sys.stdout` are process-wide, so two runs
   would mix, and a host program would have its stdout redirected.
3. **A long-lived server process.** One start, and callbacks become possible.
   Needs a new protocol, lifetime rules and authentication. Revisit together
   with approvals.

## Public API

Five new names in `aetheris.__all__`, from a new module `aetheris/sdk.py`:
`run`, `stream`, `Run`, `Result`, `AgentError`. They are promised until the
next major version, so everything after `prompt` is keyword-only.

```python
def run(prompt: str, *,
        cwd: str | os.PathLike[str] | None = None,
        model: str | None = None,
        resume: str | None = None,
        allowed_tools: str | Sequence[str] = (),
        disallowed_tools: str | Sequence[str] = (),
        auto_allow: bool = False,
        append_system_prompt: str = "",
        max_turns: int | None = None,
        timeout: float | None = None) -> Result: ...

def stream(prompt: str, *, ...the same...) -> Run: ...
```

| Argument | Becomes | Notes |
| :--- | :--- | :--- |
| `prompt` | stdin | Not an argument: no length limit, not visible in `ps`, may start with `-` |
| `cwd` | the child's directory | Default: the caller's |
| `model` | `--model=X` | `name` or `provider:name` |
| `resume` | `--resume=ID` | `Result.session` of an earlier run |
| `allowed_tools`, `disallowed_tools` | `--allowedTools R...`, `--disallowedTools R...` | Same rule syntax; a single string is one entry |
| `auto_allow` | `--auto-allow` | Default `False`: an unapproved tool is refused and the turn goes on |
| `append_system_prompt` | `--append-system-prompt=X` | On the command line, so the OS limit applies (about 32 KB on Windows) |
| `max_turns` | `--max-turns=N` | Requests to the model |
| `timeout` | a timer in the SDK | Seconds for the whole run, start-up and the caller's loop body included |

Checked before anything is started, as `ValueError`:

* a blank `prompt`;
* `resume` given but blank. With `SAVE_CHAT_HISTORY` off, `Result.session` is
  `""`; passing that on would silently start a new conversation;
* a rule that is blank or starts with `-`. `--allowedTools` takes several
  values, so `"--auto-allow"` in the list would otherwise become a flag;
* `max_turns` below 1, or `timeout` not above 0.

### `Result`

A frozen dataclass, the `result` line with every field always present:

| Field | Type | |
| :--- | :--- | :--- |
| `text` | `str` | The final answer |
| `tool_calls` | `list[dict[str, Any]]` | `name`, `arguments`, `outcome` (`ok`, `error`, `refused`), `seconds` |
| `tokens` | `dict[str, int]` | `prompt`, `completion`, `total`, `requests`; `{}` when the run failed |
| `seconds` | `float` | |
| `provider`, `model`, `session` | `str` | Filled from the `start` event when a failed `result` lacks them |
| `error` | `str` | `""` on success |

Keys it does not know are ignored, so a newer harness does not break it.

### `Run`

| Member | Behaviour |
| :--- | :--- |
| iteration | Yields each event as the `dict` that `docs/setup.md` documents: `start`, `text`, `tool_use`, `tool_result`, `result`. Unknown types are passed on. After a `result` with an `error`, the next step raises `AgentError` |
| `result` | The `Result` once the `result` event has arrived, `None` before, and `None` for good after an early `close()` |
| `close()` | Stops the run if it is still going. Safe to call twice, and from another thread |
| `with` | `close()` on the way out |

Events stay plain dicts **(call)**: one format, documented once, for Python
and for anything else that reads the pipe. `text` events are fragments, cut
wherever the model's stream was cut; joining them also includes what was said
between tool calls, while `result.text` is only the final answer.

`run()` is `stream()` read to the end, returning `.result`.

### `AgentError(RuntimeError)`

`str(e)` is the reason, `e.result` is what there was (`Result | None`),
`e.status` the exit status (`int | None`).

| What happened | `str(e)` | `e.result` |
| :--- | :--- | :--- |
| Model not pulled, provider down, a hook dropped the prompt | the `error` field | set |
| `--max-turns` reached | `stopped at --max-turns N` | set, with the partial text |
| `timeout` ran out | `timed out after N s` | set, `text` being the fragments received so far |
| Terms not accepted, session not found, bad flag: no `result` line | end of stderr, colours removed | `None` |
| The process died | `aetheris exited with status N` and the end of stderr | `None` |

`max_turns` raises instead of returning **(call)**: the command line exits 1
there too, and a half-finished job should not look finished. The partial
answer is in `e.result.text`.

## How a run works

### Starting

```text
[sys.executable, "-c", BOOT, <directory holding the aetheris package>,
 "-p", "--output-format", "stream-json", ...flags]
```

`python -m aetheris` cannot be used: it puts the current directory, which is
the project, first on `sys.path`, so a `requests.py` in a cloned repository
would run. `python -I` also drops user-site packages, which breaks
`pip install --user`. `BOOT` instead:

1. removes `""` from `sys.path` before importing anything but `sys`;
2. puts the directory holding the package on the path for the one
   `import aetheris`, then takes it off, so the child runs the same copy the caller imported and
   its neighbours do not shadow the standard library;
3. sets stdin to UTF-8. The harness already does this for stdout and stderr;
   on Windows stdin would be the locale code page;
4. calls `aetheris.app.cli()`.

Tried with `requests.py`, `ollama.py`, `json.py`, `typing.py` and
`aetheris.py` planted in the project: none ran.

`Popen` gets `start_new_session=True` on POSIX (Ctrl+C goes to the caller,
which then stops the run in order) and `CREATE_NO_WINDOW` on Windows, as
`mcp_client` does. stderr goes to a temporary file, not a pipe: an unread pipe
fills up and blocks the child. A broken pipe while writing the prompt is
ignored; the reason is in stderr and is reported as above.

### Reading

One JSON object per line. A line that is not a JSON object with a `type` is
not an event; it is kept as text for the error message only.

### Stopping

`close()`, a timeout, an exception inside iteration and `__del__` all use one
function, under a lock:

1. list the child's descendants with `psutil` (already a dependency);
2. POSIX: SIGINT, wait up to 1 s, SIGINT again, wait up to 2 s;
3. list the descendants again if the child is still there (it may have started
   more), then kill it and every listed one still alive;
4. wait for the child, close the pipe and the temporary file.

Windows goes straight to step 3 **(call)**: a console signal needs a console
shared with the caller, which a GUI program or a service does not have.

Why it has this shape, measured on the current code with `sleep` running
under `run_cmd`:

| Tried | Took | The command afterwards |
| :--- | :--- | :--- |
| SIGINT once | 7.7 s | stopped |
| **SIGINT, 1 s, SIGINT** | **1.25 s** | **stopped, session saved** |
| SIGTERM or SIGKILL | at once | **still running** |
| SIGTERM handled as Ctrl+C | - | stopped, but the turn **carried on** and exited 0 |
| SIGTERM handled as `SystemExit` | 0.2 s | **still running** |
| Kill the `psutil` tree | 0.01 s | stopped; this turn is not saved |

Once a stop has begun, whatever the child still reports does not count as
success: a timeout raises even if a `result` line arrives a moment later.

On Python 3.10 the first SIGINT cancels only the running tool, so the turn may
go on for the second before the next one. Step 3 still bounds it.

## Changes to the harness

Two, both in `aetheris/app.py`, both also right for a person at a shell:

1. **Stop when the reader is gone.** `_headless`'s `send()` writes to a closed
   pipe, `events.emit` swallows the error, and the turn runs to the end: with
   the reader gone, a later `write_file` still happened. `send()` turns
   `OSError` into `SystemExit`, which `emit` lets through. This is what ends
   the run when the calling program is killed outright. It takes effect at the
   next event, so a command already running is waited for.
2. **`--resume` failures go to stderr under `-p`.** "No saved session
   matches" is printed to stdout, where the answer belongs.

`events.py` and the wire format do not change.

## Compatibility and docs

* `aetheris/__init__.py`: the five names in `__all__`, `_PUBLIC` and the
  `TYPE_CHECKING` block. There is no `aetheris/run.py` or `stream.py` to clash
  with; none may be added later.
* `tests/test_compat.py`: `LIBRARY`, `SIGNATURES` and `METHODS` gain the new
  names, the field names of `Result` are pinned, and so are the keys of each
  event type. The format becomes part of the promise.
* `docs/library.md`: a "Running the agent" section first, with permissions,
  sessions, errors, threads and the limits below. README's Library row,
  ARCHITECTURE's module list, `CHANGELOG.md` (Compatibility table and entry).
* A minor version: names are added, none change.

## Limits to document

* Each run is a new process and pays the start-up, MCP servers included.
* Two runs resuming one session at once: the last to finish is what is saved.
* Runs in one directory share its files. Three at once each kept a session of
  their own, but nothing orders their edits.
* Trust in a project's `.mcp.json`, `.permissions.json`, hooks and plugins is
  decided in an interactive session; until then they are not used.
* Cancelling an `asyncio.to_thread` call does not stop the run; pass
  `timeout`, or call `Run.close()`.

## Tests

`tests/test_sdk.py`, a script like the others, against
`tests/fakes/fake_ollama.py` with a throwaway home:

1. `run()` returns the text, tool calls, tokens and session; Korean and a
   prompt starting with `--` arrive intact.
2. `stream()` yields `start` first and `result` last, and a `text` event
   arrives before the run is over.
3. Refused without a rule, `ok` with `allowed_tools`, `ok` with `auto_allow`.
4. `resume` carries the earlier messages.
5. Each row of the `AgentError` table; the partial text after `max_turns`.
6. Each `ValueError`, with no process started.
7. Modules planted in `cwd` do not run.
8. Stopped by `close()`, by `with` after a `break`, and by `timeout`, each
   while a command runs: the command is gone, within 5 s.
9. The calling program killed with SIGKILL: no later file is written (POSIX).
10. Three runs on threads: each gets its own answer.
11. More than a pipe buffer of stderr does not block the run.
12. `aetheris.sdk` does not load `aetheris.config`.

`tests/test_headless.py` gains the two harness changes.

## Not verified yet

* Windows: the tree kill and UTF-8 on stdin. CI runs the suite there.
* Python 3.10: the double SIGINT. Everything above was measured on the pipx
  venv's Python on Linux.

## Related, outside this work

`TODO.md` lists a Claude-format hook whose stdout has a banner line before its
JSON as fail-open: its "deny" is ignored. Unattended runs lean on hooks more,
so it should be fixed before the SDK is released, as its own commit.

## Left to the builder

Private names, how the module is split into functions, the exact wording of
errors not quoted here, and how much stderr is kept (about 2000 characters).
