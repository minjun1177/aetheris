# Running Commands

[← README](../README.md)

## Running Commands

`run_cmd` captures the command's output, so nothing the command prints reaches
the user's screen while it runs - including a prompt. An interactive program
therefore used to hang the whole app: it sat waiting on stdin with its question
captured and invisible, and there was no way to tell what it wanted or to answer
it.

The fix is not to deny it stdin. **The model answers the prompt.** The command
keeps a live pipe, and when it goes quiet its output so far is handed over with
a session id - see below. A command that never finishes is stopped at
`config.CMD_TIMEOUT` (120s) along with everything it started, and whatever it
printed first is kept.

### Background commands

A dev server, a watcher, or a build that takes ten minutes should not hold the
turn. `run_cmd` with `background` set starts the command and returns at once:

```
[Success] Started in the background as job b1: `npm run dev`. You will be told
when it ends, with the end of its output.
```

| | |
| :--- | :--- |
| **Reading it** | `read_background` with the job id - what it printed since the last read, and whether it is still running |
| **Stopping it** | `end_process` with the job id, or `/tasks stop b1` yourself |
| **Being told it ended** | In the middle of a turn, before the model's next request. At an empty prompt, by a turn of its own (`BACKGROUND_WAKE`, on). Otherwise at the start of the next turn |
| **Input** | None. Its stdin is closed, so a program that asks something gets end-of-file rather than hanging |
| **Limits** | `BACKGROUND_MAX_JOBS` running at once (4); the newest `BACKGROUND_OUTPUT_CHARS` of each job's output kept |

A job that is stopped on purpose is not announced. Every job still running is
killed when the harness exits. `/tasks` lists them with the loops and schedules.

**A command that runs long moves there on its own.** A `run_cmd` still running
after `AUTO_BACKGROUND_SECONDS` (30) becomes a job the same way, with what it
has printed so far, and the turn goes on; Ctrl+B while it runs does it at once
(press it twice under tmux, whose prefix key it is). A command that is waiting
for input is reported as waiting, not moved. Your own `!command` is never
moved. `/set AUTO_BACKGROUND_SECONDS 0` leaves only the key.

### Answering a program while it runs

`run_cmd` does not wait for the command to finish. It stays connected, draining
output as it appears, and when the command is waiting the output so far comes
back with a session id:

```
추측:

[Waiting] 'python3 game.py' is still running and has printed nothing for 0.6s,
so it is most likely waiting for input. Answer it with send_input:
    {"name": "send_input", "arguments": {"session": "s1"}}
```

The model reads the prompt, answers it with `send_input`, and gets whatever the
program prints next - one exchange per turn, until the program exits. That is
how it tests something it has just written: it plays through the program
itself. `end_process` stops one that will not exit. The first few answers can
also be sent up front in a `<stdin>` block on `run_cmd`.

**Telling "waiting" from "busy".** Going quiet proves nothing on its own - a
program that is merely computing looks identical from outside. The best signal
each platform offers is used, strongest first:

| Signal | Where | What it proves |
| :--- | :--- | :--- |
| The output ends without a newline (`추측: `) | everywhere | It is shaped like a prompt |
| `/proc/<pid>/syscall` says a thread is parked in `read()` on fd 0 | Linux | It really is waiting on stdin - and a "no" is trusted too |
| The process tree has burned no CPU | Windows, macOS | It is idle, but sleeping and waiting look the same |
| Silence lasting `CMD_WAIT_TIMEOUT` | everywhere | Nothing better was available |

On Linux the `/proc` answer is exact in both directions, so a `sleep 3` is
simply waited out. Windows and macOS have no equivalent, so idle CPU only
shortens the wait to `CMD_IDLE_GRACE` instead of ending it - a long silent
pause may be offered to the model as a prompt, and an empty `send_input` picks
the output back up when it turns out not to be one.

To see what a given machine can actually manage:

```bash
python tests/test_platform.py
```

It prints which signals are available there, then runs a prompt, a silent
sleep, a busy loop and a runaway command through `run_cmd`. On Linux it does
the whole thing twice, the second time with `/proc` switched off - which is
exactly the code Windows and macOS run, so the fallback can be checked without
leaving Linux. It exits non-zero if anything fails.

A command that never stops printing is killed at `CMD_TIMEOUT` along with
everything it started, and at most `CMD_MAX_SESSIONS` live commands are kept.

**Text that is not ASCII.** A command's output is decoded as UTF-8 first,
because UTF-8 is the only candidate that can report that it is wrong - almost
any byte is legal cp949, so guessing a code page first would silently turn good
text into mojibake. If the bytes turn out not to be UTF-8, which is what a
Python older than 3.15 printing to a pipe on Korean Windows produces, the
console code page takes over for the rest of that command - both for what it
prints and for what `send_input` sends back to it.

### The Python VM

`run_python` is a Python process kept alive beside the harness, for working
something out before committing to it. It is aimed squarely at the small local
model this harness is built around: `gemma4:e4b` cannot hold an intermediate
result in its head, cannot reliably do arithmetic in prose, and will state what
a regex matches rather than find out.

```
<tool_call>
{"name": "run_python", "arguments": {}}
<content>
import statistics
scores = [88, 92, 79, 95, 61]
print("mean", statistics.mean(scores))
sorted(scores)[-2]
</content>
</tool_call>
```

```
[Success] ran in 0.04s.

mean 83

=> 92

(kept for your next run_python call: scores, statistics)
```

Four things it does that `run_cmd python3 -c "..."` does not:

- **The code does not have to survive a JSON string.** It arrives in a
  `<content>` block, byte for byte, exactly as a file body does. Escaping a
  snippet into a shell argument inside a JSON value is two levels of quoting,
  and it is the single thing a 4B model gets wrong most often.
- **It remembers.** One process holds its globals across calls, so the model
  can compute, look at the answer, and compute again. The result names what it
  just defined, so the model knows what it still has. `reset` empties it.
- **The last expression is answered.** `2 ** 10` on its own prints nothing
  under `python -c`; here it comes back as `=> 1024`. A model reaches for a
  calculator far more readily when the calculator answers.
- **It is a scratchpad, not the project.** The process runs in
  `~/.aetheris/vm/session-<pid>`, a directory of its own for this run of the
  harness, so a stray `open(..., "w")` lands there rather than in the
  repository - and never in an auto-commit. The files stay for the rest of the
  session (`/vm stop` and `/vm reset` keep them) and are deleted when it ends:
  on exit, or on `/clear`. A directory left by a harness that crashed is swept
  the next time a VM starts. Every result names the files that call wrote and
  says they are not in the project, and a `FileNotFoundError` says where the
  code looked - a model that cannot see the directory otherwise assumes it is
  the project's. The project is still on its
  `PYTHONPATH`, so a function that has just been written can be imported and
  tried; nothing is written back to it, not even a `__pycache__`.

Answers for anything the code reads with `input()` go in a `<stdin>` block, one
per line, so a prompt can be tried without the `run_cmd` / `send_input` dance.

**It is isolation from mistakes, not from a hostile program.** The code runs as
you, with your files and your network, and there is no pretence otherwise -
which is why `run_python` still goes through the approval prompt, and why it
counts as changing the world, so a read-only deepthink stage refuses it exactly
as it refuses `run_cmd`. What the separate process does buy is that a runaway
loop, a 40GB allocation or a hard crash takes down the scratch process and not
the harness.

**The wall-clock kill is the guarantee; the memory cap is an optimisation on
top of it.** On Linux the process is additionally held to `VM_MEMORY_MB` of
address space, so an over-large allocation comes back as a `MemoryError` the
model can read and the VM survives. macOS accepts that `setrlimit` call and
does not enforce it, and Windows has no `resource` module at all - on both, the
same allocation runs until `VM_TIMEOUT` stops it and the VM is restarted. The
runaway is contained everywhere; only Linux turns it into a tidy error.
`VM_FILE_MB` is enforced wherever `RLIMIT_FSIZE` is.

Any of the three ways it can die - the `VM_TIMEOUT` kill, a crash, an
`os._exit()` - loses the namespace, and the result says so in as many words.
Silence there would leave the model referring to variables that no longer
exist, and the next error would be a `NameError` explaining nothing.

### Sandbox

`/set SANDBOX on` runs everything the model starts - `run_cmd`, `run_python`
and the auto-verify check - inside an OS sandbox. Your own `!command` is never
confined.

| | |
|---|---|
| Reads | anywhere |
| Writes | the project, every `/add-dir` directory, and a per-session scratch dir that stands in for `/tmp` (`TMP` on Windows) - except the project's `.git`, which stays read-only |
| Network | blocked on Linux and macOS unless `SANDBOX_NETWORK` is on. **Not blocked on Windows** |
| Local sockets | on Linux and macOS, the socket files there are when a command starts - under `/run` and `/var/run`, `SSH_AUTH_SOCK`, a unix `DOCKER_HOST`, and Docker's, Colima's, OrbStack's and GnuPG's in your home - are masked, with `SANDBOX_NETWORK` on too: through the Docker socket a command is root on the machine, through an agent it signs as you. So `ssh` and `docker` do not work in the sandbox. A socket in the project itself is left alone. **macOS is checked by CI only** |

| OS | Tool |
|---|---|
| Linux | `bubblewrap` (`bwrap`): `apt install bubblewrap` |
| macOS | `sandbox-exec`, which ships with the system |
| Windows | a low-integrity token. The writable directories are labelled low while the sandbox is in use; the labels they had are remembered in `sandbox-labels.json` and put back on `/set SANDBOX off`, on exit and at the next start |

**Important:** only what the model runs through `run_cmd`, `run_python` and
auto-verify is confined. **Hooks, MCP stdio servers and linters (diagnostics)
run outside the sandbox**, with your full access.

The harness's own git (auto-commit, `git_status`, the status line) also runs
outside it, and so does yours. Either would run what a sandboxed command put in
`.git/config` or `.git/hooks`. So the whole `.git` of the project is read-only
in the sandbox, and cannot be removed or renamed to put another in its place;
nor can the project's folder, or one between it and an `/add-dir` around it.
On Windows that is because aetheris holds it open, so **there you cannot rename
or delete `.git` yourself either** until aetheris ends or `/set SANDBOX off`.
`git status`, `git diff` and `git log` work there;
**`git add`, `git commit` and the rest that change the repository do not**: the
model has to ask for `sandbox: false`, and you are asked. Auto-commit goes on
without a question, as the harness makes those commits. While the sandbox is on,
the harness's git ignores the repository's hooks and `core.fsmonitor`, and will
not run in a repository whose `.git` holds a `commondir` - a file that points
git at another directory's config, which only a linked worktree's git dir
should have. Your own git is protected in the project's `.git` alone: do not
trust a repository that a sandboxed command made further down.

A sandboxed command can still `git init` a repository of its own - in a
project that is not one, or in a subdirectory - and write that repository's
config, whose filter or diff driver the harness's git would run. So the first
time a directory is made writable to the sandbox, the `.git` entries already
in it are recorded in `~/.aetheris/sandbox-git.json`. While the sandbox is on,
the harness's git uses no other `.git` there, in this session or a later one.
**If you `git init` such a directory yourself** after the sandbox has run
there, delete `sandbox-git.json` and start aetheris again.

A repository further down -
a submodule, a nested clone - keeps a config that a sandboxed command can write,
so with the sandbox on the harness's git does not run in one: a change there is
not committed, and `/undo` takes it back from a copy. `git_status` and the
status line show a submodule that is at another commit, but not one that only
holds uncommitted changes. To have such a repository committed to, start
aetheris in its own folder. The harness's git also runs nowhere that git would
take settings from another file inside the project, there or not: one that the
config includes, however indirectly or on another branch, a git directory kept
in a folder of it, or your `~/.gitconfig` when the project is your home folder.
A command that is still running could otherwise make one just before git reads
it - so git is also told which repository it is in, and never looks for one.
It is told by `GIT_DIR`, `GIT_COMMON_DIR` and `GIT_WORK_TREE`, which a filter of
your own inherits: one that runs git in *another* repository has to unset them.

**Important:** with `SANDBOX` on and the tool missing, the command is refused
with an install hint. It is never run unconfined. `/doctor` shows which case
you are in.

`run_cmd` takes `sandbox: false` for the one command that must write elsewhere
or use the network. That call **always asks you**, even in auto mode or with an
allow rule, and offers no "always allow". A failed command that looks like a
sandbox denial carries a hint telling the model about it.
