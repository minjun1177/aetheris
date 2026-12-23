# Python SDK: `run()` and `stream()` - design

Date: 2026-12-23, revised the same day after an independent review. Status:
approach settled in conversation, design awaiting approval. Items marked **(call)** were decided by the author, not the user.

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
* Leaving the `with` block, a timeout, or the end of the calling program,
  however it ends, stops the run **and the commands it started**. No further
  tool call starts once a stop has begun.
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

* The SDK allows something `aetheris -p` would refuse. It adds no approval of
  its own, and accepts neither the terms of use nor a project's untrusted
  config on the person's behalf. What the person has already saved does apply:
  with `AUTO_ALLOW` on in `settings.json`, tools run although the caller left
  `auto_allow` at `False`.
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
| `prompt` | stdin | Not an argument: no length limit, not visible in `ps`, may start with `-`. `/name` runs a custom command, as with `-p` |
| `cwd` | the project directory | Default: the caller's. Made absolute before the start |
| `model` | `--model=X` | `name` or `provider:name` |
| `resume` | `--resume=ID` | `Result.session` of an earlier run |
| `allowed_tools`, `disallowed_tools` | `--allowedTools R...`, `--disallowedTools R...` | Same rule syntax; a single string is one entry |
| `auto_allow` | `--auto-allow` | `False` adds nothing, it does not switch a saved `AUTO_ALLOW` off. A tool nothing allows is refused and the turn goes on |
| `append_system_prompt` | `--append-system-prompt=X` | On the command line, so the OS limit applies (about 32 KB on Windows) |
| `max_turns` | `--max-turns=N` | Requests to the model |
| `timeout` | a timer in the SDK | Seconds from the moment the prompt is handed over, the caller's loop body included |

Checked before anything is started, as `ValueError`:

* a blank `prompt`, or one that cannot be written as UTF-8;
* a `cwd` that is not a directory;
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
| creation | `stream()` starts the process at once, not at the first step. A failure of the run itself is raised by iteration |
| iteration | Yields each event as the `dict` that `docs/setup.md` documents: `start`, `text`, `tool_use`, `tool_result`, `result`. Unknown types are passed on. When the run failed, the step after the last event raises `AgentError`, once; after that, and after `close()`, iteration just ends |
| `result` | The `Result` once the `result` event has arrived, `None` before, and `None` for good after an early `close()` |
| `close()` | Stops the run if it is still going, and returns when it is gone. Safe to call twice, and from another thread |
| `with` | `close()` on the way out. Leaving early is not a failure and raises nothing, even if the timeout had just run out |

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
| A frozen program (`sys.frozen`), whose `sys.executable` is not Python | says so; nothing is started | `None` |
| The process died | `aetheris exited with status N` and the end of stderr | `None` |

`max_turns` raises instead of returning **(call)**: the command line exits 1
there too, and a half-finished job should not look finished. The partial
answer is in `e.result.text`.

## How a run works

### Starting

```text
[sys.executable, "-c", BOOT, <directory holding the aetheris package>, <project>,
 "-p", "--output-format", "stream-json", ...flags]
```

`python -m aetheris` cannot be used: it puts the current directory, which is
the project, first on `sys.path`, so a `requests.py` in a cloned repository
would run. `python -I` also drops user-site packages, which breaks
`pip install --user`. Cleaning `sys.path` in `BOOT` is not enough either: with
`PYTHONPATH=":/x"`, which `export PYTHONPATH=$PYTHONPATH:/x` gives when it was
unset, Python turns the empty entry into the current directory at start-up,
and a planted `sitecustomize.py` ran before `BOOT` did. So:

1. `Popen` starts in the directory holding the package, not in the project;
2. `BOOT` removes `""` from `sys.path`, puts the package's directory on it for
   the one `import aetheris`, then takes it off: the child runs the same copy
   the caller imported, and its neighbours do not shadow the standard library;
3. only then does it `os.chdir` to the project and call the child half of
   `aetheris/sdk.py`.

Tried with that `PYTHONPATH` and `sitecustomize`, `usercustomize`, `requests`,
`ollama` and `psutil` planted in the project: none ran, and tools did run in
the project.

`Popen` gets `start_new_session=True` on POSIX and `CREATE_NO_WINDOW` on
Windows, as `mcp_client` does. stderr goes to a temporary file, not a pipe: an
unread pipe fills up and blocks the child.

### stdin is the lifeline

The caller writes the length of the prompt and the prompt, as UTF-8 bytes, and
**keeps stdin open**. The end of stdin means stop. The operating system closes
it whenever the caller goes away, `SIGKILL` included, so one mechanism covers
`close()`, a timeout and a dead caller, on every platform.

The child half, before `cli()`:

1. resets SIGINT to Python's default handler. A caller that ignores SIGINT (a
   script started with `&`, some CI) passes that on, and then no signal works;
2. moves stdin to a private, non-inheritable descriptor, points descriptor 0 at
   the null device, reads the prompt, and leaves it in `sys.stdin` as text;
3. starts a daemon thread that waits for the end of the private descriptor.

When it comes, the thread:

1. lists the descendants with `psutil` (already a dependency), marks the
   process as stopping, and points stdout at the null device, so nothing is
   reported after a stop and a full pipe cannot hold up the exit;
2. raises SIGINT in the main thread (`pthread_kill`; `raise_signal` on
   Windows), waits up to 1 s, raises it again, waits up to 2 s;
3. if the main thread is still busy, kills the descendants and calls
   `os._exit(130)`.

When `cli()` does return, the main thread kills what is left of the listed
descendants and exits with 130.

### Reading

One JSON object per line. A line that is not a JSON object with a `type` is
not an event; it is kept as text for the error message only. A caller that
stops reading without closing holds the run up once the pipe is full: that is
intended, and documented.

A run succeeded if, and only if, a `result` line with an empty `error`
arrived. A timer that fires just after it changes nothing. After that line the
child gets 10 s to exit, then it is killed; the result stands.

### Stopping, on the caller's side

`close()` closes stdin, waits up to 5 s, and as a last resort kills the child
and its descendants. It never closes stdout under a thread that is reading:
that thread would get `ValueError: readline of closed file` and lose buffered
events. The reading side drains to the end and closes it; `close()` does so
only when nobody is reading.

* **Timeout:** a daemon `threading.Timer` holding only a weak reference, so an
  unclosed `Run` neither delays the caller's exit nor is kept alive by it. It
  is cancelled when the `result` line arrives.
* **`__del__`:** closes stdin and does not wait.
* **An exception inside iteration**, `KeyboardInterrupt` included: `close()`,
  then the exception goes on. stdin is closed first, so a second Ctrl+C during
  the wait still leaves the child stopping by itself.

### What was tried

Against the current code with a prototype of the above, on Linux with Python
3.13 and 3.10, `sleep` running under `run_cmd`:

| Stop | Took | Command left running | Later tool ran |
| :--- | :--- | :--- | :--- |
| stdin closed | 0.8-1.7 s | no | no |
| stdin closed, inside a sub-agent's command | 0.3-1.8 s | no | no |
| Caller killed with SIGKILL | 0.8-1.8 s | no | no |
| Caller ignores SIGINT | 0.7-1.4 s | no | no |
| Signals have no effect at all | 3.1 s | no | no |
| Pipe full and nobody reading | 0.4-0.5 s | - | - |

Rejected, each for something seen:

| Instead | Problem |
| :--- | :--- |
| SIGINT once | 7.7 s: the running tool is waited for |
| SIGTERM or SIGKILL | The command keeps running |
| SIGTERM as `SystemExit` | The command keeps running |
| SIGTERM as Ctrl+C | The tool takes it as "cancel this command"; the turn carried on and exited 0 |
| SIGINT twice, without the check in `dispatch_tool` | On 3.10 the next tool still ran |
| Noticing a closed stdout | Only at the next event, and a sub-agent's calls send none |

## Changes to the harness

1. **No new tool call while stopping.** `events.py` gains a `stopping`
   `threading.Event`, and `tools.dispatch_tool`, which every tool call goes
   through, a sub-agent's too, raises `SystemExit(130)` when it is set. Only
   the SDK's child sets it.
2. **Every `--resume` failure goes to stderr under `-p`**, no match and several
   matches alike. Today both are printed to stdout, where the answer belongs.

The wire format does not change.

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
* Ctrl+C reaches only the main thread. Runs on worker threads go on, and
  Python waits for those threads before it exits: pass `timeout`, or keep the
  `Run` objects and close them.
* A caller that forks (`multiprocessing` with `fork`) while a run is open
  copies the lifeline; the run then ends when the last copy is closed.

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
7. Modules planted in `cwd`, `sitecustomize.py` included, do not run, with
   `PYTHONPATH` starting with an empty entry.
8. Stopped by `close()`, by `with` after a `break`, and by `timeout`, each
   while a command runs, once inside a sub-agent: the command is gone within
   5 s and the tool call scripted after it did not happen.
9. The calling program killed (`Popen.kill`): the child is gone, the command
   too. Once more with SIGINT ignored in the caller (POSIX).
10. Three runs on threads: each gets its own answer.
11. More than a pipe buffer of stderr does not block the run.
12. `aetheris.sdk` does not load `aetheris.config`.
13. `close()` from another thread while one iterates: iteration ends without a
    `ValueError`.
14. An unclosed `Run` with a long `timeout` does not delay the caller's exit.
15. A loop body that is still busy when `timeout` runs out, although the run
    itself had finished in time: the result is delivered and nothing raises.

`tests/test_headless.py` gains the two harness changes.

## Not verified yet

* Windows: all of the stopping (`raise_signal`, moving descriptor 0, the tree
  kill). CI runs the suite there, and `os._exit` after 3 s is the fallback.
* macOS, and Python 3.11, 3.12 and 3.14: left to CI.

## Related, outside this work

Unattended runs lean on hooks more, and a Claude-format hook whose stdout had a
banner line before its JSON was fail-open: its "deny" was ignored. That was
fixed on 2026-12-23 (`450f93c`, `f671eb2`), so nothing else has to come first.

## Left to the builder

Private names, how the module is split into functions, the exact wording of
errors not quoted here, and how much stderr is kept (about 2000 characters).
