# Configuration

[← README](../README.md)

## Configuration

Most behaviour is reachable from a slash command, and those changes last for the
session. **`/set` changes what it starts as, without editing any source.**

```
/set                      every setting, with the changed ones marked
/set NUM_CTX 32768        change one - for this session and the next
/set NUM_CTX default      put it back to what config.py says
```

What was changed is written to `~/.aetheris/settings.json` - the `SIDEBAR`
settings to [`sidebar.json`](#the-sidebar) beside it - and applied over
`config.py` at startup. **Only the deviations are recorded**, so a default that
improves in a later version still reaches you if you never overrode it - writing
all sixty out would freeze this release's values the first time you changed one.

A setting is any `UPPER_CASE` name in `config.py` holding a number, a switch, a
string or a list, so a setting added there is settable the moment it exists.
What is *not* settable is named rather than listed, and it is a short list: the
system prompt and the model (they have commands of their own), live state such
as the session title, facts about the machine, the two tool-result markers
(invariant 5.9 - a protocol, not a preference), and the paths under
`~/.aetheris`, which `AETHERIS_HOME` moves together.

Values are checked against the type the setting already has - `on`/`off` for a
switch, a number for a number, commas for a list - and a negative number is
refused, because none of them mean anything below zero and one fails much later
and somewhere else. Nothing above zero is second-guessed: this file was always
editable by hand, and the same latitude belongs here. A `settings.json` that
will not parse is not used: [the copy from when it last did](#a-file-broken-by-hand)
is.
A name in it that this version does not know - a typo, or a setting from a
newer release - is named at start-up and left in the file: `/set` rewrites only
the entry it changes, so it neither drops that name nor a change another
running Aetheris made.

`config.py` is still where the defaults live, and where each one is commented.
The settings worth knowing:

| Setting | Default | What it does |
| :--- | :--- | :--- |
| `MODEL` | `gemma4:e4b` | The Ollama model used until `/connect` or `/model` says otherwise. Not a `/set` setting: those two commands choose it, and remember it per provider |
| `OLLAMA_HOST` | `http://localhost:11434` | Where the Ollama daemon is. `/set OLLAMA_HOST http://box:11434` points the harness at another machine - the chat, the model list, the tool-support probe and the summariser all follow it. While this is at its default a `$OLLAMA_HOST` in the environment is honoured instead; changing it here wins over both |
| `NUM_CTX` | 65536 | Context window asked of Ollama, and the one used for any model whose own is unknown. A hosted model that reports its window (Anthropic, Gemini, many OpenAI-compatible servers) uses that instead; `/context <tokens>` sets one model's by hand. The system prompt and tools alone are ~6-8k tokens, so below 16384 there is no room left to work in (the harness says so rather than compressing). A big window costs GPU memory for the KV cache: on an 8GB card Ollama may spill to the CPU and slow down - lower it there with `/context` |
| `NUM_PREDICT` | 6144 | Output cap. Must be an int - every hosted API rejects a float |
| `UPDATE_CHECK` | `True` | Look once a day, in the background, for a newer Aetheris on PyPI and say so once. Nothing is installed without `/update` and a yes |
| `VIM_MODE` | `False` | Vi keys in the prompt: Esc for normal mode, `i` back to insert. The line under the prompt says `-- INSERT --` or `-- NORMAL --`. Applies at the next prompt, no restart |
| `STATUS_LINE_COMMAND` | `""` | A command whose first line is drawn over the mode line. It is given the session as JSON on stdin - `session_id`, `cwd`, `model.id`/`display_name`, `workspace.current_dir`/`project_dir`, `context.used_tokens`/`window`, `mode`, `version` - the same keys Claude Code's `statusLine` gets, so one script serves both. Re-run at most every 0.3s, given 2s; a failing command shows nothing and `/doctor` says why. Empty: Claude Code's `statusLine` from `~/.claude/settings.json` when `CLAUDE_COMPAT` is on |
| `CLAUDE_COMPAT` | `True` | Read Claude Code's own settings where Aetheris has an equivalent (today: `statusLine`) |
| `READ_CLAUDE_MD` | `True` | Read Claude Code's instructions files - the `CLAUDE` ones in the list under [Instructions files](#instructions-files). Off, a project's Claude Code notes stay Claude Code's alone; the other names are read as before |
| `SIDEBAR` | `True` | The panel on the right of a wide terminal: session, context, todos, sub-agents, jobs, MCP servers, changed files, folder and branch. Never under `-p`, on a dumb terminal or the legacy Windows console |
| `SIDEBAR_WIDTH` | 42 | Its width in columns, 20 or more |
| `SIDEBAR_MIN_COLUMNS` | 121 | The narrowest terminal it is shown on; below it the transcript has the full width |
| `SIDEBAR_MIN_ROWS` | 20 | The shortest terminal it is shown on |
| `SIDEBAR_SECTIONS` | all six | What it shows, top to bottom; one left out is off - see [The sidebar](#the-sidebar) |
| `TURN_BELL_SECONDS` | 30 | Ring the terminal bell when a turn that took at least this long ends - not after Ctrl+C, and never into a pipe. 0 turns it off |
| `PROVIDER_RETRIES` | 3 | Times a request refused with 429 or a 5xx, or a dropped connection, is tried again - after 1, 2 and 4 seconds, or as long as `Retry-After` asks, up to a minute. Never once a reply has started arriving. 0 turns it off |
| `OLLAMA_KEEP_ALIVE` | `30m` | How long Ollama keeps the model loaded after a request. Its own default is five minutes, after which the next turn waits for the model to load again. `-1` keeps it loaded; empty leaves it to the server |
| `OLLAMA_TEMPERATURE` | unset | Sampling temperature sent to Ollama. Unset sends nothing and the Modelfile decides; `/set OLLAMA_TEMPERATURE none` puts it back |
| `OLLAMA_SEED` | unset | A fixed seed, for runs that have to be repeatable - a benchmark, a comparison |
| `NATIVE_TOOLS` | `True` | `False` forces the `<tool_call>` text protocol everywhere |
| `MAX_TOOL_CALLS` | 10 | Tool calls per turn before asking whether to continue. Not under `-p`, where nobody can answer and `--max-turns` is the ceiling |
| `AUTO_ALLOW` | `False` | `True` is `/automode on` from startup - no approval prompts |
| `ACCEPT_EDITS` | `False` | `True` starts in the `accept-edits` mode: file writes, edits, copies and moves inside the project run without asking; commands, deletes and paths outside it still ask, and nothing under a `.git` is written by any file tool. Shift+Tab or `/mode` changes it for the session |
| `PERMISSIONS_ENABLED` | `True` | Whether `.permissions.json` rules are consulted at all |
| `SECRET_REDACT` | `True` | Whether `.env` values are hidden from the model and pasted back in by the harness - see [Secrets in `.env`](permissions.md#secrets-in-env) |
| `SECRET_MIN_LENGTH` | 8 | Below this a value is a word like `dev`, not a secret, and hiding it would rewrite every result that mentions it. The harness's own keys (provider and MCP) follow it downwards, never above 8 |
| `SECRET_FILES` | `[]` | Extra filenames to treat the way `.env` is treated |
| `SECRET_RULES` | `[]` | Rules for the calls that may have a `.env` secret filled in: an exact command, or a `call_api` URL pattern - see [A command that uses a secret](permissions.md#a-command-that-uses-a-secret) |
| `SECRET_USE` | `ask` | A call using a secret that no rule covers: `ask` (even in auto mode), `blind` (it runs, and the model gets the exit code only - no protection from a model out to get the key) or `deny` |
| `SECRET_ASK_TIMEOUT` | `120` | Seconds that question waits before it is a no |
| `KEYRING_ENABLED` | `True` | Keep saved API keys in the OS keyring where there is one. `/set KEYRING_ENABLED off` moves them into `providers.json` (0600) at once, and `on` moves them back. `AETHERIS_KEYRING=off` in the environment still switches it off |
| `GIT_AUTO_COMMIT` | `True` | A commit per AI edit, so `/undo` has something to take back |
| `AUTO_VERIFY` | `True` | Run the project's own check after a turn changes a file |
| `VERIFY_TIMEOUT` | 90 | Seconds one check gets before it is killed and turned off |
| `VERIFY_OUTPUT_CHARS` | 2000 | Of a failing check, how much of the tail the model is shown |
| `TDD_VERIFY_FAILURES` | 6 | Failed checks a `/tdd` request may go through before it stops - more than the ordinary budget, since staying in the loop is the point |
| `LINT_ON_EDIT` | `True` | Lint each `.py` file a tool writes (ruff, else pyright, else a syntax check) and return the problems with the result |
| `LINT_TIMEOUT` | 15 | Seconds one linter run gets |
| `LINT_OUTPUT_CHARS` | 1500 | How much of the diagnostics the model is shown |
| `LSP_DIAGNOSTICS_WAIT` | 3.0 | Once a reply's tool calls have run, how long to wait for a plugin's language server to report on what they wrote; what comes later goes with the next message. See [skills-and-mcp.md](skills-and-mcp.md#language-servers) |
| `SANDBOX` | `False` | Run what the model starts (`run_cmd`, `run_python`, auto-verify) in an OS sandbox: readable everywhere, writable only in the project, `/add-dir` directories and a scratch dir. With the tool missing the command is refused. See [running-commands.md](running-commands.md#sandbox) |
| `SANDBOX_NETWORK` | `False` | Let a sandboxed command use the network. Off blocks it on Linux and macOS; Windows cannot block it either way |
| `HOOKS_ENABLED` | `True` | Run the hooks in `~/.aetheris/hooks.json` and a trusted `.hooks.json` |
| `HOOK_TIMEOUT` | 30 | Seconds one hook gets before it counts as failed |
| `HOOK_OUTPUT_CHARS` | 2000 | How much of what a hook printed is kept |
| `DEEPTHINK` | `False` | Start with the six-stage chain on |
| `DEEPTHINK_MAX_PASSES` | 3 | Times the chain may start over when the final check says it is not done |
| `SUBAGENT_MAX_TURNS` | 12 | Turns a sub-agent gets before it must report |
| `SUBAGENT_MAX_DEPTH` | 1 | 1 means sub-agents cannot hire sub-agents |
| `SUBAGENT_MODELS` | (empty) | Models `spawn_agent` may be run on, named in the system prompt so the model can choose - `provider:model` for another provider |
| `BACKGROUND_MAX_JOBS` | 4 | Background commands running at once; one more is refused |
| `BACKGROUND_OUTPUT_CHARS` | 200000 | Of one background command's output, the newest kept |
| `BACKGROUND_WAKE` | on | A background command that ends while the prompt is empty starts a turn |
| `AUTO_BACKGROUND_SECONDS` | 30 | A `run_cmd`, MCP, `search_web`, `get_url` or `call_api` call still running after this long becomes a background job and the turn goes on; Ctrl+B does it at once. 0 leaves only the key |
| `SHOW_THINKING` | `False` | Show a reasoning model's scratch work |
| `STORE_THINKING` | `False` | Keep it in the history too. Expensive on a local model |
| `CHANNEL_ENABLED` | `True` | Join the board other harnesses in this project share |
| `CHANNEL_CLAIMS` | `True` | Refuse an edit to a file another agent is holding |
| `CHANNEL_CLAIM_TTL` | 1800 | Seconds a `claim_files` claim lasts |
| `CHANNEL_WRITE_TTL` | 300 | ...and one taken automatically by writing a file |
| `CHANNEL_STALE` | 120 | Heartbeat age past which an agent is presumed gone |
| `CHANNEL_POLL_SECONDS` | 2 | How often an idle prompt looks for a new message |
| `CHANNEL_AUTO_TURN_MAX` | 3 | Turns in a row a direct message may start at an idle prompt that do nothing; a turn that reads, changes or runs something refills it. 0 for no ceiling |
| `MENTION_MAX_CHARS` | `40000` | Ceiling on what one `@path` may add to the context |
| `FILE_MAX_DISPLAY_LENGTH` | 1000 | Characters `read_file` and `get_url` hand over before they are cut short, unless `RETURN_ALL_FILE_CONTENT` (`/fullcontent`) is on |
| `REMOTE_ENABLED` | `False` | Open the remote-control door at every start. `/remote on` opens it for one session |
| `REMOTE_HOST` | `127.0.0.1` | What the remote binds to. `/remote on lan` binds every interface for one session. An address others can reach is treated as `lan` is |
| `REMOTE_PORT` | 8765 | The port it tries first; the next 19 are tried before it gives up |
| `REMOTE_LINES` | 500 | Transcript lines kept for the remote to scroll back through |
| `REMOTE_ASK_TIMEOUT` | 300 | Seconds a question waits on the remote before it counts as a no |
| `REMOTE_PAIR` | `lan` | When a browser must also type a code shown on this terminal: `lan` (whenever other machines can reach the port), `always` or `never` |
| `REMOTE_MAX_BAD_TOKENS` | 20 | Wrong tokens from one address before it is shut out |
| `REMOTE_LOCKOUT` | 300 | Seconds it is shut out for. The first wrong token is reported at the prompt either way |
| `AUTO_TITLE` | `True` | Let the model name each new session |
| `SAVE_CHAT_HISTORY` | `True` | Write session files at all |
| `SESSION_TITLE_MAX_LEN` | 60 | Longest session title |
| `SESSION_SLUG_MAX_LEN` | 48 | Longest session file name made from a title |
| `CMD_TIMEOUT` | 120 | Seconds before a runaway command is killed |
| `CMD_WAIT_TIMEOUT` | 8 | Silence before a command is called "probably waiting" |
| `CMD_IDLE_TIMEOUT` | 0.6 | Seconds of silence after which a live command's output is looked at |
| `CMD_OUTPUT_CHARS` | 6000 | Output one read of a live command returns; the newest is kept, and the whole of a longer one is saved in the session's scratch directory for `read_file`, which reads it without asking |
| `CMD_SESSION_LIFETIME` | 900 | Seconds a live command may sit idle before it is killed |
| `VM_TIMEOUT` | 20 | Seconds a `run_python` snippet gets before the VM is killed and restarted |
| `VM_OUTPUT_CHARS` | 4000 | Ceiling on what one snippet may print back; the middle is dropped |
| `VM_MEMORY_MB` | 512 | Address space the VM may take. Enforced on Linux; accepted and ignored on macOS, absent on Windows. 0 for no limit |
| `VM_FILE_MB` | 64 | Largest file the VM may write. POSIX only; 0 for no limit |
| `MCP_ENABLED` | `True` | Attach MCP servers on startup |
| `MCP_LAZY_TOOLS` | `True` | Announce a big MCP server by name; send its tools when asked |
| `MCP_LAZY_MIN_TOOLS` | 6 | Tools a server needs before it is announced rather than described |
| `MCP_BACKGROUND_TIMEOUT` | 3600 | Seconds an MCP call waits for its result once it has moved to the background (`MCP_CALL_TIMEOUT` before that) |
| `MEMORY_IMPORTANT_MAX` | 20 | Memories marked `important` that the system prompt will carry |
| `MEMORY_IMPORTANT_CHARS` | 600 | Characters of each one before it is cut, with a note saying to `read_memory` for the rest |
| `IMAGE_MAX_EDGE` | 1568 | Long edge an attached image is resized to, which is what the hosted providers scale to anyway |
| `IMAGE_MAX_BYTES` | 5242880 | Ceiling on one image after any resize - the strictest of the four APIs |
| `IMAGE_MAX_PER_MESSAGE` | 4 | Images one message may carry |
| `NOTES_TITLES_MAX` | 40 | Project-note titles the system prompt will list |
| `NOTE_MAX_CHARS` | 20000 | Ceiling on one note, which comes back into the conversation whole |
| `SEARXNG_URL` | `""` | A self-hosted search instance to prefer over the public sources |
| `SEARCH_MAX_RESULTS` | 5 | Results `search_web` returns unless the call asks for another number |
| `SEARCH_PAGE_CHARS` | 60000 | Text kept of each fetched page for ranking |
| `SEARCH_SOURCE_TIMEOUT` | 12 | Seconds one search source gets |
| `SEARCH_FETCH_TIMEOUT` | 10 | Seconds one result page gets to download |
| `SEARCH_TOTAL_TIMEOUT` | 25 | Seconds the sources get together; a source still out by then is left behind |
| `SEARCH_QUERY_MAX_CHARS` | 200 | Longest `search_web` query. A query leaves the machine without a question, so data does not ride in one |
| `URL_ALLOW_PRIVATE` | `False` | Let `get_url` and the pages `search_web` reads reach this machine and its network. Off, they reach public addresses only; `call_api`, which asks, reaches anything |
| `GET_URL_QUIET_CHARS` | 300 | A `get_url` address longer than this is asked about first - a long URL is how data leaves inside one |
| `GET_URL_READER` | `direct` | `jina`: `get_url` reads pages as markdown through r.jina.ai - every URL it fetches is sent there - and fetches directly when that fails. `JINA_API_KEY` in the environment raises its limits |

The rest are tuning knobs for search, MCP and command sessions; they are
documented in the sections above, commented where they are defined, and all of
them are listed by `/set`.

State that outlives a session lives outside `config.py`:

Everything about *you* lives in one directory, `~/.aetheris`. Everything about
*a project* is read from that project's own directory first, and from
`~/.aetheris` second - so a repository can carry its own rules, servers and
skills, and they win.

| Path | Holds |
| :--- | :--- |
| `~/.aetheris/providers.json` | The connected provider and any API keys typed at `/connect` - unless a keyring holds them (*Where keys are kept*). Owner-only on POSIX, and no tool may touch it |
| `~/.aetheris/mcp-oauth.json` | Logins to MCP servers that need OAuth (`/mcp login`). Owner-only on POSIX, and no tool may touch it |
| `~/.aetheris/sandbox-git.json` | With `SANDBOX` on: the `.git` entries each directory had when sandboxed commands were first allowed to write there, so the harness's git uses no `.git` one of them made (*Running commands*). No tool may touch it |
| `~/.aetheris/sessions/*.json` | Conversation transcripts, named after the session title, each recording the directory it was last worked in so `-c` can find it |
| `~/.aetheris/memory.json` | The long-term key-value memory |
| `~/.aetheris/history` | Input history for the prompt |
| `~/.aetheris/channel/*.json` | One board per project: which harnesses are running in it, what they have said to each other, and which files each is holding |
| `~/.aetheris/vm/session-<pid>/` | The `run_python` scratch directory - where the VM runs and anything it writes ends up; deleted when the session ends |
| `~/.aetheris/settings.json` | The settings `/set` changed - only those, never the whole table |
| `~/.aetheris/sidebar.json` | The same for the `SIDEBAR` settings - see [The sidebar](#the-sidebar) |
| `./.permissions.json`, then `~/.aetheris/permissions.json` | Allow and deny rules |
| `./.mcp.json`, then `~/.aetheris/mcp.json` | MCP server declarations |
| `./skills/`, then `~/.aetheris/skills/` | Skills |

Set `AETHERIS_HOME` to put that directory somewhere else - two profiles, or a
throwaway one for trying something out. Set `AETHERIS_KEYRING=off` - or
`/set KEYRING_ENABLED off` - to keep keys in `providers.json` even where a
keyring is available.

**Upgrading from simple-harness.** The directory was `~/.localchat` before
1.0.0, and the rename does not move it. If `~/.localchat` is there and
`~/.aetheris` is not, that stays the home and is read exactly where it is -
your sessions, memory and saved keys carry over because nothing happens to
them. Move it yourself if you would rather have the new name:

```bash
mv ~/.localchat ~/.aetheris        # optional, and only once
```

`LOCALCHAT_HOME` is still read when `AETHERIS_HOME` is unset, and
`SIMPLE_HARNESS_ACCEPT_TERMS` still counts as agreeing to the terms, so a shell
profile or an unattended job that sets either one keeps working untouched.

Before 0.2.0 the sessions, the memory and the input history were written into
whatever directory the harness started in. If you have those, they are not read
any more and nothing has moved them; the harness names them at startup and
prints the one line that moves them across.

---

## The sidebar

What the panel shows between the title and the folder is `SIDEBAR_SECTIONS`, a
list drawn from the top. A name left out is off:

| Name | Section |
| :--- | :--- |
| `context` | Context use |
| `todo` | The todo list |
| `agents` | Sub-agents at work |
| `jobs` | Background jobs and live shells |
| `mcp` | MCP servers |
| `files` | Changed files |

```
/set SIDEBAR_SECTIONS todo,mcp,context     these three, in this order
/set SIDEBAR_SECTIONS default              all six again
```

All but `context` show only while they have something to list. Where the
terminal is too short for everything, the last ones are cut first.

The `SIDEBAR` settings are saved in `~/.aetheris/sidebar.json`. To edit them by
hand, make or open that file; it is read at the next start, or at `/restart`:

```json
{
  "SIDEBAR_SECTIONS": [
    "context",
    "todo",
    "agents",
    "jobs",
    "mcp",
    "files"
  ],
  "SIDEBAR_WIDTH": 42
}
```

### Sections of your own

`SIDEBAR_CUSTOM`, in the same file, holds sections you make. Each has a name,
and shows where `SIDEBAR_SECTIONS` lists that name:

```json
{
  "SIDEBAR_SECTIONS": ["note", "todo", "log", "weather"],
  "SIDEBAR_CUSTOM": {
    "note": {"text": "1.6.0 by Friday"},
    "log": {"file": "build.log", "from": "end", "lines": 5},
    "weather": {"command": "curl -s 'wttr.in/Seoul?format=3'", "every": 600}
  }
}
```

| Key | Default | What it does |
| :--- | :--- | :--- |
| `text` | | Shown as written; `\n` starts a new line |
| `file` | | A file's lines. A relative path is looked for in the folder you work in, so `TODO.md` is each project's own; a link there that leads out of the folder is not followed |
| `command` | | What a shell command prints. It is given the session as JSON on stdin, as `STATUS_LINE_COMMAND` is, and has 10 seconds |
| `lines` | 10 | How many lines are shown |
| `from` | `start` | Which end they are taken from: `start` or `end` |
| `every` | 10, a file 2 | Seconds between looks at a command or a file |

Give each section one of `text`, `file` and `command`. A file that is not there,
or a command that prints nothing, hides its section; a command that fails says
so in it, and is tried again within 30 seconds. One that is still running after
its 10 seconds counts as failed, whatever it printed: `tail -n 5 app.log`, not
`tail -f`. At most 64 KB of a file or an
output is read, colours are taken out, and a line too long for the panel is cut.
Commands run only while the panel is on screen.

A name that does not exist is said at start-up, and that entry is left at its
default. Version 1.5.0 kept these settings in `settings.json`: what is still
there counts until `sidebar.json` says otherwise.

## A file broken by hand

`settings.json`, `sidebar.json`, `permissions.json`, `hooks.json` and `mcp.json`
in `~/.aetheris/` are copied each time they are read well, to
`settings.json.last-good` and so on beside them, readable by you alone. When one of them does not read - a comma too many, an
empty file after a crash - the copy is used, and start-up says which file it is,
where it is broken and that the older copy is in use. So a slip in
`permissions.json` does not take your deny rules with it.

The broken file is left as it is for you to mend. `/set` over a broken
`settings.json` or `sidebar.json` writes a good one from the copy, and keeps the
broken one as `settings.json.unreadable`. With no copy yet, the new one holds
only what `/set` knows; take the rest, such as your own sidebar sections, from
the `.unreadable` one. A file you delete is not brought back,
and its copy goes with it at the next start.

Only a file that is not a JSON object counts as broken. One wrong value in a good file is
skipped by itself and said, as before.

`providers.json` is never copied, since it can hold API keys and one you remove
has to be gone. Broken, it is said at start-up, and nothing in it is used. A
project's own files are not copied either; version control has them.

## Instructions files

Standing instructions for the model are kept in plain markdown files and added
to the end of the system prompt. **A directory contributes one file**: the
first of these names that exists in it.

```text
CONVENTIONS.md   .clauderc   AGENTS.md   CLAUDE.md   .claude/CLAUDE.md
CLAUDE.local.md
```

The second line is Claude Code's file for what you keep out of version
control: it is read **beside** the directory's file, not instead of it.

| Where | Read | What it is for |
| :--- | :--- | :--- |
| `~/.aetheris/` (the harness's home) | In **every** project, first | How you like to work anywhere: language, tone, habits |
| The top of the git working tree | When you are anywhere inside it | The repository's conventions |
| Each directory between there and the current one | When you are in it or below it | Rules for one part of the tree |

They are read broadest first, so where two disagree the one nearest the current
directory comes last. Outside a git repository only the current directory's file
is read, and the same goes inside a repository whose top is your home folder or
above it (a dotfiles repository) - that is not a project. A file is cut at
20,000 characters. A change is picked up when the system prompt is next built,
for example by `/clear`.

**Imports.** As in Claude Code, `@path` in an instructions file adds that file
after it - relative to the file that names it, `~/` for your home, and an
imported file's own imports too, four deep. Not inside backticks or a fenced
block, and not an address like `me@example.com`; a path that is not a file is
left as written.

**Important:** a project's file imports only from inside the project - it
arrives with a clone, and an import would otherwise put any file on the machine
into what is sent to the provider. Your own file in `~/.aetheris/` may import
from anywhere. The harness's key files are never imported. The same holds for
the project's files themselves: an instructions file that is a symlink to a file
outside the project is not read. All imports together stop at 40 files and
80,000 characters, and the prompt says so when they do.
