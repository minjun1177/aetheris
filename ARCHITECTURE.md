# ARCHITECTURE

For anyone - person or model - about to change this codebase. It says where
things are, what may not be broken, and what to touch for the change you have in
mind. `README.md` and `docs/` say what the harness does and how to use it; this
says how it is put together.

Read §2 and §5 before editing anything. They are short and they are where the
mistakes are.

---

## 1. What this is

A terminal AI assistant, ~47,000 lines of Python, no framework. It talks to
Ollama, Anthropic, OpenAI and Gemini over plain HTTP (no vendor SDKs), gives the
model 48 tools, and runs them with the user's approval. It can also hand whole
turns to an agent hosted on Attacca and run the tools that agent calls back
for (§8d).

The design constraint that explains most of the odd decisions: **it has to work
with a 4-billion-parameter local model.** Such a model cannot reliably escape a
source file into a JSON string, cannot be trusted to follow "do not edit yet",
and will report success it did not verify. Wherever you see machinery that looks
like distrust of the model, that is what it is, and it is load-bearing.

---

## 2. One turn, end to end

The single most useful thing to know. Follow it once and most of the codebase
falls into place.

```
app.main()                                      app.py
│
├─ read a line from the user
├─ if it starts with "/" → slash command, continue the loop
│
├─ channel.turn_note()  → what the other agents here said   channel.py → §8
│  appended as its own user message, ahead of the next line
├─ messages.append({"role": "user", "content": <what they typed>})
├─ save_session(messages, id)                   session.py
│
├─ provider.drives_turns ? attacca.run_turn(messages)  attacca.py → §8d
├─ config.DEEPTHINK ? deepthink.run(messages)   deepthink.py  → §7
│                   : chat_turn(messages)       llm_client.py
│                     └─ context.manage_context first
│
└─ chat_turn(messages)                          llm_client.py
   │
   │  loop until the model stops calling tools:
   │
   ├─ channel.turn_note(mid_turn=True)  → anything said since the last
   │  request, appended before this one. Not on the first pass: what
   │  the person typed has to stay last there.            channel.py → §8
   ├─ context.fit_turn(messages)  → what the turn has read so far, cut to the
   │  window. Before every request but the first.         context.py → §5.6b
   ├─ tools = native_tools() if the provider supports it else None
   ├─ text = await stream_reply(messages, tools=..., calls_out=[])
   │  │
   │  └─ providers.current().stream(messages, tools=...)     providers.py
   │     yields {"text":…} {"thinking":…} {"tool_call":…} {"done":…}
   │     · text is printed through StreamFilter (hides <tool_call>, <think>)
   │     · thinking is printed only if SHOW_THINKING, never stored
   │     · tool_call events land in calls_out
   │     · done carries the token counts → context.observe_usage
   │
   ├─ calls = _from_native(calls_out) if calls_out
   │          else parse_tool_calls(text)          ← the JSON repair engine
   │
   ├─ if no calls → return the text. The turn is over.
   │
   └─ for (name, arguments) in calls:
      ├─ result = tools.dispatch_tool(name, arguments)        tools.py  → §4
      └─ messages.append({"role": "user",
                          "content": f"[Tool Result for '{name}']:\n{result}"})
      loop
```

Two things to notice, because a lot depends on them:

**A tool result is a `user` message, not a `tool` message.** The history is a
flat list of `{"role", "content"}` and nothing else, whatever the provider.

**A native tool call is written back into the history as `<tool_call>` text**
(`llm_client._render_call`). So a session recorded against Anthropic replays
against Ollama, the summariser and token estimator only ever see one format, and
`session.py` needs no notion of tool calls at all. On the way out, a request
that carries tools to OpenAI or Ollama gets each paired call and result back in
the API's own shape (`providers.tool_turns`); Anthropic and Gemini stay text,
because a call sent back there must carry signed reasoning the history does not
keep.

---

## 3. The data shapes

Four shapes carry everything. Keep them exactly.

**Message** — the only history format. There is no other.

```python
{"role": "system" | "user" | "assistant", "content": str}
```

`content` is always a plain string. A tool result is a user message beginning
`[Tool Result for '<name>']:\n`. `messages[0]` is always the system message.

**Stream event** — what every provider yields, whatever it speaks.

```python
{"text": str}                    # answer text, as it arrives
{"thinking": str}                # scratch work; never enters history
{"tool_call": {"name": str, "id": str, "arguments": dict,
               "error": str}}    # "error" only when the arguments would not parse
{"done": True, "prompt_tokens": int, "completion_tokens": int,
 "cached_tokens": int,          # prompt tokens the provider served from its
                                # own cache; 0 on Ollama, which reuses its KV
                                # cache locally and reports nothing
 "total_seconds": float, "eval_seconds": float}
```

A provider may yield any of these in any order. `done` comes last.

**Tool call** — what dispatch takes, from either protocol.

```python
(name: str, arguments: dict)
```

**Tool spec** — `toolspec.Tool` and `toolspec.Param`. One table, two renderings:
`prompt_schema()` for the text protocol, `native_schema()` for the real one.

---

## 4. `dispatch_tool` - every tool call goes through here

`tools.dispatch_tool(name, arguments)` in this order. Anything that must apply
to *all* tools belongs here and nowhere else.

1. **Normalise** — a string `arguments` is JSON-parsed; anything else becomes `{}`.
2. **Display** — `_fmt_tool_call`.
3. **Deepthink read-only gate** — refuses a world-changing tool during a
   planning stage (§7). `_changes_things` decides: `_CHANGES_THINGS` for the
   built-ins, and every MCP tool not marked `readOnlyHint`.
   Then `_writes_harness_control`: a write to a home file that decides what the
   harness may run (`settings.json`, `sidebar.json`, `permissions.json`, `hooks.json`,
   `mcp.json`, `trusted-configs.json`) is refused before any rule is read.
4. **Another agent's claim** — `_claimed_by_another` refuses a write to a file
   a different harness in this project is in the middle of changing (§8).
5. **Permission rules** — `deny` returns without reaching the handler; `allow`
   sets `config.POLICY_AUTO_ALLOW` so the handler's approval prompt passes.
   That flag, `SUBAGENT_DEPTH`, `SUBAGENT_QUIET` and `UNATTENDED` are context
   variables (`config._PER_AGENT`), so sub-agents running side by side or in
   the background each read their own; a call that writes files holds
   `tools._CHANGING` from its snapshot to its commit.
   Then the person's `pre_tool` hooks (`hooks.py`): one that exits non-zero
   refuses the call with `[System]` before any approval prompt is drawn.
6. **Run** — `_run_tool` looks the name up in `toolspec`, binds the arguments
   through it, calls the handler. MCP tools and the two MCP resource tools are
   handled after that lookup fails.
7. **Auto-commit** — `_commit_if_changed` commits a file the tool changed, if
   the tool reported `[Success`.
8. **Claim what changed** — `channel.note_write` holds those same files for a
   few minutes, so the next agent to walk into one is stopped and told who to
   ask. Both this and the commit read `_paths_written`, so they cannot disagree
   about what a call actually wrote.
9. **Note it for auto-verify** — `verify.note_written`, reading the same
   `_paths_written`. Then the `post_tool` hooks: a failing one cannot undo the
   call, so what it printed is appended to the result as `[Hook] ...`. Noted, not run: the project's check belongs after the
   whole reply's tool calls, not between two of them, so `chat_turn` runs it
   (§7a).
10. **Name the failure** — `_name_the_failure` puts the call in front of an
   `[Error]` result: `[Error] run_cmd(command='python3 boom.py'): Command
   failed (exit code 1).` Arguments are truncated so a file body cannot push
   the error off the top. `[System]` is left alone - see below.

A refusal from step 3, 4 or 5 returns a string starting with `[System]`. That
prefix is a contract: `chat_turn` counts consecutive `[System]` results and ends
the turn after three, so a model cannot spend its whole budget on a closed door.
Step 10 rewrites `[Error]` and never `[System]`, because rewriting the prefix
would break that counter. It is also why an auto-verify failure is appended as
a *message* rather than returned as a tool result: it starts with `[System]`
too, and three of them in a row would end the turn at exactly the point the
model was being asked to keep working.

---

## 5. Invariants

Each of these was a bug once. Breaking one is silent.

**5.1 The tool table is the only tool list.** `toolspec.TOOLS` generates the
system prompt *and* binds dispatch arguments. `tools._check_registry` raises at
first dispatch if a tool has no handler, a handler is undescribed, or a
handler's arity does not match its spec. Never hardcode a tool list anywhere
else.

**5.2 `config.py` is the base of the import graph, and importing it runs
nothing.** It imports `atomic` and `paths`, defines the settings and reads
`settings.json` and `sidebar.json` over them. The system prompt is built by
`app._compose_system_prompt` when a conversation starts, never at import: built
there it ran `systemprompt` - and through it `providers`, `mcp_client`,
`skills` and `vault` - against a `config` that was half defined, and nothing
read the result before `app` built it again. Keep `config` importing nothing
above it.

**5.3 History is plain text, always.** No structured tool blocks, no
provider-specific shapes. Native tool calls are rendered back to `<tool_call>`
text before being stored. Break this and session files, `/load`, context
compression and the token estimate all need a second code path.

**5.4 Thinking never enters history.** `strip_thinking` runs before the
assistant message is appended, unless `STORE_THINKING`. On a local model the
reasoning is often longer than the answer, and the context budget is small.

**5.5 Ollama keeps the text protocol when its model cannot do better.**
`OllamaProvider.supports_native_tools` is a per-model property, not a class
attribute. A model whose template cannot format a tool call will never make one;
the text protocol plus the JSON repair engine is the only thing that works for
it. Anything that fails - daemon down, model unknown - means text.

**5.6 Tool-call repair never invents an argument.** `llm_client` will close
brackets a model left open, but a reply that *stopped mid-value* is reported as
unparseable instead. Guessing there would let `write_file` write an empty string
over a real file.

The envelope is repaired on the same terms. A model with no tool-calling
template writes the call in a markdown fence, or names it `tool_name`, or nests
it under a `tool_call` key - all of which used to parse to nothing, ending the
turn with no tool run and no error. `_fenced_tool_calls`, `_rename_to_name` and
`_unwrap_envelope` read those, and each is deliberately narrow: a fence is only
considered when the reply holds no `<tool_call>` at all, an unlabelled fence has
to decode to a tool that exists, and a lone key is only an envelope when its
only value is a dict carrying a name. Widening any of them turns an answer's
code block into a tool call.

**5.6a An allow rule stops at the command it names.** `run_cmd` goes through a
shell, and rules match text, so `run_cmd(git status)` also matches
`git status && rm -rf ~`. `permissions.chains_a_second_command` downgrades that
to the prompt. It never touches `deny`, and it never turns an `ask` into
anything stricter. An empty pattern - `write_file()` - is rejected at load
rather than matching everything, which is what it used to do.

**5.7 Files that must survive a crash are written through `atomic.py`.**
Sessions, memory, permission rules, saved API keys. `open(path, "w")` truncates
before it writes; being killed in between empties the file. Use
`atomic.write_json(path, data, private=True)` for anything holding a secret -
`private` keeps it owner-only for the whole write, which `open()` then `chmod`
does not. POSIX only: Windows has no mode bits, so `private` buys nothing there
and `test_durability.py` says so instead of asserting a "600" that cannot
exist. A file it is about to replace that does not read as JSON is kept beside
it as `*.unreadable`: read as empty, it was written over, and a comma too many
cost every saved key.

**5.6b A tool result is trimmed only as much as the budget forces, and from the
middle.** Two separate bugs lived here.

Trimming ran at a flat 3000 characters on every `manage_context`, whatever the
budget: with a 65536 context and 49,000 tokens spare, a 12,000-character file
read came back as a quarter of itself and the rest was gone for good. It is
budget-driven now - `_TRIM_STEPS` is tried loosest first and stops at the first
ceiling that fits, with 24000 as a plain backstop because `read_file` has no
ceiling of its own.

And it kept only the front, which for a traceback means keeping "Traceback
(most recent call last):" and deleting "RuntimeError: kaboom" - the one line
that says what went wrong. Both ends are kept now; the front still matters for
the results that are not errors.

`manage_context` runs once per turn, before it, so neither bug touched a result
the model had just asked for - they shredded what it had read *earlier*.
Deepthink is where that hurts, because each of its six stages is another
`manage_context` over the same conversation.

Once per turn was not enough on its own: a turn that reads file after file
outgrows the window by itself, and Ollama then drops the oldest messages, the
request among them. `fit_turn` runs inside the tool loop, before each further
request. It cuts what the last reply asked for only when cutting everything
older was not enough, and summarises the middle when that was not either. What
the person asked for, and anything they said since, stays word for word; when
that alone does not fit, nothing is summarised, as it would make no room.

**5.7a State that is about the person goes in `paths.home()`; state that is
about a project stays with the project.** Sessions, memory, input history and
the saved keys are the person's, and resolve under `~/.aetheris` - never to a
relative path. `.permissions.json`, `.mcp.json` and `skills/` are the
project's, and are read from the working directory first so a repository can
carry its own and win.

Writing the first group relative to the working directory is what this used to
do, and it only looked harmless while the harness was run as `python app.py`
from its own checkout: as an installed command it scattered files wherever you
happened to start, and split one memory into one per directory. `paths.py` is
stdlib-only and imports nothing local, so `config` and every module that must
load without it can use it (5.2).

Nothing is ever moved on the user's behalf. `sessions` and `memory.json` are
ordinary enough names that acting on sight would eventually destroy real work,
so `strays_in_cwd()` reports and stops.

One session file still records a directory: the one it was last saved from.
That is the only thing `-c` has to go on. Sessions are the person's and stay in
one place, so "the session I was in here" cannot be answered by where the file
lives - it has to be written down when the session is. `session.latest_in_dir`
compares them through `realpath` and `normcase`, so a symlink or a differently
cased spelling of the same directory is the same directory; a file written
before the format recorded one is never picked, because a wrong guess at which
conversation to reopen is worse than saying there is none.

**5.8 Auto-commit takes only the paths the tool named.** `git commit` is given
those paths explicitly. Never let it sweep up the index - the user's staged work
is not ours to commit.

**5.9 `[System]` prefixes a refusal.** See §4. `[Error]` prefixes a failure, and
both are `config.TOOL_REFUSAL_PREFIX` and `config.TOOL_ERROR_PREFIX` - one copy
each, because `tools` writes them, `llm_client` counts them and `tui` colours
them, and none of the three can import the others.

They are **anchors, tested with `startswith`, never searched for**. Everything a
tool returns is content somebody else wrote: a page `get_url` fetched, a file
`read_file` read, whatever `run_cmd` printed. Any of it may contain either
marker as ordinary text - this repository's own source contains dozens - and a
substring test turns that into a failure report under output that was perfectly
good. `tui._fmt_tool_result` searched the whole body until it was made to match
`tools._name_the_failure` and `_commit_if_changed`, which had always anchored.

The same rule covers the terminal generally: **nothing writes to stderr while a
tool is running unless the tool failed.** A dependency's warning printed
mid-search is indistinguishable, to the person watching, from the tool breaking.
`websearch` is where this bites - see the top of that module and `strip_html`.

**5.10 Never report success you did not verify.** This applies to the code as
much as to the model: `deepthink._report_checks` counts the commands the final
stage actually ran, from the tool results, and prints that *after* the model's
prose - because the model will claim success it did not earn, and the reader
believes the last line.

**5.12 An anchor is verified or it is not used.** `read_file` returns
`50:1fa|    print(answer)`, and `edit_file` reads that row back two ways:
`tools._parse_patch` takes `38:ff7|print()` in `new_content` as a whole edit -
which line, and what it becomes - and `_parse_anchors` takes `50:1fa` in
`old_content` as the target for a replacement that changes the number of lines.

The line number alone would be a loaded gun: it points at whatever has since
moved into that position, and the model's own previous edit is enough to move
it. So every anchor's hash is checked against the file first and a mismatch is
an `[Error]` naming what is actually on that line, never a write. The one-row
form is the strict one - the text beside the anchor is the *new* line, so the
hash is the only evidence there is and it is never waived.

The parse fails *closed into the old behaviour*: one ordinary line anywhere in
`old_content` and the whole snippet is matched as text, exactly as before.
Falling back is always safe; taking over wrongly is not.

When the row also quotes the line, the quote decides and the hash does not -
in both directions. A wrong hash beside an exactly-correct line is accepted,
because three hand-copied hex characters are easier to get wrong than the line
itself. A hash that *agrees* while the quoted line does not is refused, which
is the case that matters: `HASHLINE_DIGITS` is 3, so an anchor pointing at a
position collides once in 4096 with whatever has moved into it, and the quote
is the only thing that notices. The digits went from 2 to 3 for that reason -
465 tokens on this repository's largest file, against a 1-in-256 silent
overwrite. The patterns still *read* a two-character digest, which can never
match, so a stale anchor gets "line 50 is not what 50:1f says it is; it now
reads 50:1fa|..." rather than falling through to a text match that says
nothing.

Around that sits a repair layer, in the spirit of tool-call repair (5.6):
a spelling that can only mean one thing is read rather than refused. `read_file`
prints a `|` after every anchor, so a model writes one after a span too -
`_ANCHOR_SPAN_PIPED` reads `6:cae-9:964|`, and `_parse_unhashed_anchors` reads a
row that names a line and quotes it with no hash at all - `3     print(answer)`.

Which reading was meant is not decidable from the row: `6:cae|def f():-9:964|`
is a span, and equally one anchor whose quoted text contains `-9:964|`. So
`_anchor_target` does not guess. It collects every reading that parses, asks
`_anchor_problem` whether each one *describes the file*, and takes the first
that does; when none does, it complains about the first, which is the one the
model most likely meant. A reading made only of hash-less rows that does not
describe the file is not an error at all - that is ordinary text starting with
a number, and it goes back to being matched as text.

What is never repaired is a row with no evidence at all. `3|    pass` in
`new_content` names a line and says what it becomes, and nothing there shows the
model has read what is being overwritten - so it is refused, and the refusal
carries the lines it meant, rendered exactly as `read_file` prints them
(`tools._show_lines`) so the next call can be right without a round trip to go
and look. A model is never offered a "confirm and proceed" path instead: being
asked is not being stopped, and a 4B model says yes. The same reasoning as the
read-only planning stages (§7).

A successful edit ends with `_echo_region`: the changed lines and five either
side, rendered as `read_file` prints them. Editing a line changes its hash and
changing the line count moves every anchor below, so without this the model is
holding wrong anchors the moment it succeeds, and its only recourse is to read
the whole file back into a small context. Windows merge when edits are close
and elide when they are far apart, and the listing says so when anchors outside
it have moved. It states the file, so it can be trusted the way `git diff` in
deepthink's review stage can (5.10) - nothing here is remembered or inferred.

**5.13 A tool the model cannot see is still a tool it may call.** A server's
tools cost 3,549 tokens of prompt or 4,637 of `tools` field on *every* request
(measured, one 24-tool playwright server), so `mcp_client` announces a big one
by name - 130 tokens - and `use_mcp_server` hands over the parameters when the
model asks. What that must never become is a permission system. `resolve_tool`
and `dispatch_tool` are untouched: a call to an unannounced server's tool runs,
and `note_call` loads that server so the next one is not a guess. A saving that
can refuse a call is not a saving.

Two things fall out of it. `_tool_entries` and `_raw_input_schemas` are zipped
by `native_tool_schemas`, so they filter through the same `shown_servers()` -
filtering one and not the other would pair a tool's name with another tool's
parameters. And the loaded set is read back out of the history
(`loaded_in`, `context._sync_loaded_mcp_servers`) for the reason
`LOADED_SKILLS` is: the compressor can drop the message that carried a
server's tools, and a set kept only in memory would go on claiming they were
sent.

**5.11 Two harnesses in one project must not silently overwrite each other.**
Every instance is its own process, so nothing about the conversation can tell
you another one exists. `channel.py` is the only place that knows, and the only
thing that makes it real is the refusal in `dispatch_tool` step 4 - a board
that agents can read and ignore prevents nothing.

The claim is taken automatically by whoever writes a file, not only by
`claim_files`, for the reason that runs through this whole codebase: the
protection cannot depend on the model having thought to ask for it.

It fails open, everywhere. A board that will not parse, a lock that cannot be
taken, a home directory that cannot be written - each of those lets the write
through. Coordination is worth a refusal; it is not worth a harness that cannot
edit a file because a JSON file in `~/.aetheris` is malformed.

Answering is chased the same way the rest is enforced. `turn_note` records the
agents that addressed this one directly (`awaiting_reply`), a successful
`send_agent_message` clears it, and `chat_turn` nudges once when a turn ends
with the question outstanding. It is there because two 4B models were run at
each other and the holder replied *in its own answer* - "you have my agreement
to proceed" - addressed to the other agent and delivered to nobody. A broadcast
never sets it: news needs no answer.

**5.14 The public surface only grows.** Six things belong to the people using
this and not to whoever is editing it: slash command names, `/set` setting
names, tool names, the `~/.aetheris` layout, the project files
(`.permissions.json`, `.mcp.json`, `skills/<name>/SKILL.md`) that are read from
the working directory first, and the library - the names in `aetheris.__all__`.
`tests/test_compat.py` lists all six and fails when one disappears; adding is
free and reported, never failed.

Two of them are less obviously public than the rest. A **setting name** is
public the moment it exists, because `/set` derives its list from `config.py`
rather than a table - so a rename there renames a key in somebody's saved
`settings.json`. A **tool name** is written into the history as `<tool_call>`
text whatever protocol produced it (§2), so renaming one does not just change a
prompt: it stops an old session from replaying. Nothing else inside
`aetheris.*` is covered - the modules are an implementation. `__init__.py`
exports the library lazily, through `__getattr__`, so it still imports
nothing. The parts read their timeouts through `_cfg`, so their first call loads
`config` after all - late, and writing nothing.

While the major version is 0 this is a record rather than a guarantee, and
`CHANGELOG.md` says so in as many words. It exists from 0.6.0 so that 1.0.0 can
be a promise already kept rather than one made on the day.

**5.15 A memory the model must not miss is in the prompt, not waiting to be
looked up.** Long-term memory was a store with a door on it: `write_memory` put
something in, and `read_memory` took it back out - if the model thought to ask.
A fresh session has no reason to think of it. Nothing in an empty conversation
says there is anything to find, so the fact that the user writes in Korean, or
that this project is never pushed to `main` directly, sat in `memory.json`
being correct and unread.

`write_memory` takes a third argument for that. `important=true` marks the
entry, `session.memory_prompt_section()` writes every marked entry out, and
`app._compose_system_prompt` puts that block into the system message - so it is
there before the user's first line, on a session started fresh and on one
resumed, without a tool call. Everything unmarked keeps working exactly as it
did.

Three things make it safe to put there:

* **The mark belongs to the memory, not to the call.** Saving over an entry
  without mentioning `important` keeps the mark it has; only an explicit
  `false` takes it away. A model rewriting "User name" a month later is not
  making a decision about whether the user still wants to be remembered.
* **It is bounded, and says when it cut.** `MEMORY_IMPORTANT_MAX` entries and
  `MEMORY_IMPORTANT_CHARS` each. This is prompt, which is paid for on every
  turn of every session; a model that marks forty things important should not
  quietly take a tenth of the context window. What is cut is named as cut, so
  the model knows to call `read_memory` rather than trusting half a sentence.
* **It is byte-identical between builds**, which 5.10 requires of everything in
  the prefix: the file's own order, no clock, no set iterated into text. Marking
  a memory important mid-session costs one cache miss at the next prompt
  rebuild, the same as loading a skill - and the prompt is deliberately not
  rebuilt every turn, so it costs nothing until then.

It is read in `_compose_system_prompt` rather than inside `systemprompt()`
because composing is where every other per-conversation piece already goes.

**5.16 What is true about a project is kept per project, as markdown, and the
file is the record.** 5.15 put what the model knows about the *person* in front
of it. The other half is what it knows about the *repository* - why the anchor
hash has three characters, the order the deploy runs in, the three questions
nobody has answered - and none of that belongs in a store shared by every
project, because it is not merely unhelpful elsewhere, it is wrong elsewhere.
It is also prose with headings and a code fence in it, which is not what JSON
is for.

So `notes.py` is a second store with different rules. `channel.workspace()`
decides what a project is, which is the git working tree or the current
directory when there is none, so a terminal in `src/` sees what one at the root
sees; `paths.workspace_slug` names the directory, and it is the same name the
channel board is filed under, so the two cannot come to different conclusions
about where a project ends.

One note is one file - `~/.aetheris/notes/<project>/<id>.md` - and the file is
the whole record: its name is the id, its mtime is when it was written, its
bytes are the content. There is deliberately no index beside it. An index is a
second place for "which notes exist" to be true in, and this one could disagree
with the directory the moment a person deleted a file by hand, which they can,
because the point of markdown on disk is that it opens in an editor.

Three things follow the same reasoning as 5.15:

* **The body travels as a raw block.** `<content>`, the way file bodies do. A
  note is the one kind of text most likely to contain a fenced code block, and
  asking a 4B model to JSON-escape one is asking for the failure this harness
  exists to avoid.
* **The prompt gets titles, never bodies.** A note can be a page; forty of them
  would be unbounded context charged on every turn. What a fresh session lacks
  is not the content but the knowledge that the content exists - one line per
  note buys exactly that, and `read_note` buys the rest.
* **The title list is sorted by id.** Not by mtime. This is a cache prefix
  (5.10), and ordering it by time would reshuffle the prompt every time a note
  was written, for nothing.

A note id is chosen by the model and becomes a filename, so it goes through
`paths.safe_name` - the same slug a session title gets, for the same reason.
`../../.ssh/config` loses every separator on the way through, and `note_path`
then refuses anything whose parent is not the notes directory, so loosening the
slug later cannot quietly turn an id into a way to write anywhere on the disk.

**5.17 An image rides beside the text, as a path, and the model is asked
whether it can see before one is sent.** Three of the four providers take
images, and so do a fair number of local models - Ollama reports `vision` in
the same `capabilities` list that says whether a model can call a tool, and the
4B-class model this harness is benchmarked against has it. Two things had to be
decided to make that work here, and both of them were decided by things already
in this file.

*Where an image lives on a message.* `content` is a string everywhere:
`merge_runs` concatenates it, `context` trims it, `session` replays it, and 5.3
requires the stored history to be plain text so that one format reaches all of
them. Turning content into a block list to hold a picture would have rewritten
every one of those. So an image is a sibling key, `message["images"]`, and
`providers.py` builds the four wire shapes on the way out - Ollama already uses
that exact key, Anthropic gets image blocks before the text block, OpenAI gets
a `data:` URL part, Gemini gets `inline_data`. `merge_runs_with_images` exists
because merging keeps only role and content, which would have thrown an
attachment away the moment a tool result landed on top of it.

*What the key holds: paths, not bytes.* A session file is written after every
turn. A 400KB screenshot is 550KB of base64 in every saved copy of every
conversation it appears in; the path is forty bytes. So the bytes are read at
send time and never stored, and an image deleted between one session and its
resumption is skipped rather than fatal - the rest of the conversation still
answers.

*Asking first.* `Provider.sees_images()` is True for the hosted three and
overridden for Ollama, and the reason it is worth a probe at all is that this
is the one capability whose absence is **silent**. A hosted API rejects an
image it cannot take and says so. Ollama drops it on the way in, and the model
then answers about the sentence alone - fluently, at length, about a picture it
was never shown. A wrong answer with no error in it is the worst outcome
available, so the check happens before the request and the refusal names
installed models that would have worked.

The three ways in follow the same rule, that a person should not have to know
any of the above. `@shot.png` attaches rather than pasting bytes into the
prompt; `read_file` on an image refuses and names `view_image`, because a small
model reaches for `read_file` for everything; and `view_image` cannot hand a
picture back through a string, so it leaves the path with `images` and
`llm_client` hangs it on the tool-result message it is already appending - the
same arrangement `verify` uses for a check it wants run after the turn.

**5.18 One Ctrl+C stops what is running; only a second one leaves.** Left to
`asyncio.run`, the first Ctrl+C cancels the main task - which nothing caught,
so it ended the program from the middle of an answer - and every later one is
raised as `KeyboardInterrupt` wherever the thread is, the event loop's own
code included. `app._own_ctrl_c` takes SIGINT for the life of the loop instead,
and the rule it keeps is that a press is *heard where something is listening
and nowhere else*:

| Where it lands | What the handler does |
|:---|:---|
| A turn, the prompt, a `!command`, a followed web turn (`_stoppable`) | Cancels the main task, and raises `_Signalled` as well when that task's own code is holding the thread - a tool running cannot be reached by a cancellation |
| Code that catches its own Ctrl+C (`tui.listening`: a question, a pairing code being waited on) | Raises only: every caller of `ask_the_driver` already reads Ctrl+C as its own "no" |
| Anywhere else - a slash command half-way through | Nothing now. `_deferred_interrupt` has the next prompt say how to leave, because raised here it would end the program on one press |
| Any of them, as the second press inside `EXIT_WINDOW` | Cancels and raises regardless: that one means it |

Three things follow from it. *A press is counted once*: by the handler for a
signal, by the catch site for the key an open prompt reads (the terminal is
raw there and no signal is sent), and `_interrupted` can tell the two apart by
the type it was handed. *Both a cancellation and an exception may be owed for
one press*, since the handler cannot know which will be listened to, so every
catch site calls `_absorb_cancel` - otherwise the leftover arrives at the next
prompt as a second Ctrl+C nobody pressed. And *a stopped turn is a turn that
did not finish, not one that did not happen*: the user's line and every tool
result stay in `messages`, the cut-off reply was never appended, and
`providers._as_stream` closes the generator behind the stream so the request
under it is not read to its end by a thread nobody is listening to.

To make new code stoppable, run it between `_stoppable = True` and a `finally`
that clears it, and catch `(KeyboardInterrupt, asyncio.CancelledError)` there.

The window is `EXIT_WINDOW` - a second - and how to leave is said *beside* the
prompt rather than on a line of its own: `_say_how_to_leave` sets
`promptkeys.say`, which draws the notice on the right-hand side of the row
being typed at, the same place a drag says what it copied. Printed above, the
notice cost the conversation a line for every press, and the press it described
was over in a second. A terminal without prompt_toolkit has no such row, so
there it is still printed.

### 5.19 The screen is selected from the program's account of it

A terminal selects cells and cannot be told that the `│` down a thought is not
part of the thought. So with `MOUSE_SELECT` on the prompt takes the mouse, and
a drag is resolved against `screen.ledger`: every row the program printed, as
the row it became.

| Rule | Why |
|:---|:---|
| Everything printed goes through `screen.Recorder` on `sys.stdout` | The ledger is only right if nothing reaches the terminal behind its back. It sits *under* the remote's tee and *over* `patch_stdout`'s proxy, so `screen.install()` is called wherever `remote.ensure_mirror()` is |
| What bypasses `sys.stdout` is told to it by hand (`screen.typed`) | The prompt draws on the real stream and `input()` writes from C. Both leave a row; `_account_for_prompt` and `ask_the_driver` say what it was |
| A row's block is said by whoever prints it (`screen.block`) | `"thinking"` and `"answer"` are set in `stream_reply` and `_replay_session`. A block is a run of rows of one kind, so anything unmarked between two answers already separates them |
| Where a row's text starts is read off the row (`Row.bounds`) | A gutter (`│`, `┃`, `❯`), a frame (`╭─`, `╰─`), or the two-space margin. The renderer is not asked: it has no say in what a tool result looks like |
| `promptkeys.press` repaints every row above the prompt before lighting one | The ledger is an account, not a reading. Drawn from it first, the screen *is* the ledger for the length of the drag, so what is copied is what was lit even where the two had drifted |
| A highlight is put out before the rows move (`Ledger.on_change`, and `watch`'s `closing`) | Lit rows that scroll take the highlight into the scrollback with them, where nothing can repaint it. A prompt closing on the last row scrolls too, so it is put out before that drawing, not after |
| Where the prompt is comes from `promptkeys.watch`, not `rows_above_layout` | prompt_toolkit knows its row as of the last time it asked the terminal. A command menu opening under a prompt at the bottom pushes every row up, and when it closes `rows_above_layout` goes back to the old figure - eight rows out. `watch` keeps the tallest the prompt has been since it asked |
| A drag held while the wheel turns, or at the top edge, scrolls itself (`promptkeys.scroll`), and the button coming up puts the screen back | The terminal's scrollback is cells the ledger cannot select from, so the rows a drag scrolls to are drawn over the screen from the ledger (`frame(..., scroll)`) and the bottom is drawn again after. Held still at the edge, the mouse reports nothing, so a timer scrolls it |
| The wheel hands the mouse back (`hand_back`), a key takes it again (`take_back`) | A terminal reports all of the mouse or none. Scrolling back matters more than the one notch it costs to find out the person wants to |

To make something new selectable as a unit, print it inside
`with screen.block("<kind>"):`. To print something that does not go through
`sys.stdout`, call `screen.typed` with what it left on the row.

---

## 6. Module map

Every module lives in `aetheris/`, and imports it by the package name:
`from aetheris import config`, `from aetheris.tui import _hr`. The
tree below leaves that prefix off for readability; on disk `app.py` is
`aetheris/app.py`. Tests and the two documents sit outside the package.

Layered by what may import what. A module may import anything above it.

```
app.py            the loop, slash commands, session lifecycle
  └ llm_client.py chat_turn / stream_reply / the JSON repair engine
      └ tools.py  dispatch_tool + every tool handler
          └ sandbox.py  the OS sandbox around run_cmd, run_python, auto-verify
              └ winsandbox.py  its Windows half: a low-integrity token
      └ context.py token budget, trimming, compression
      └ verify.py the project's own check, run after a turn that wrote a file
  └ deepthink.py  the six-stage chain
  └ plugins.py    Claude Code's installed plugins and /plugin folders
  └ claudesetup.py  Claude Code's own skills and MCP servers, asked about once
      └ agents.py the agent files spawn_agent can hire
      └ claudecompat.py  Claude Code's names, both ways (imports nothing local)
  └ subagent.py   spawn_agent's own conversation loop
      └ worktree.py   the git worktree an isolated sub-agent works in
  └ scheduler.py  /loop and /schedule: what is due, and when
      └ background.py run_cmd's background jobs, and which have ended
  └ channel.py    the board the harnesses in one project share
  └ remote.py     the token-locked door a browser drives this session through
      └ qr.py    a QR encoder, stdlib only, for the link that door prints
      └ vm.py     the Python scratch process behind run_python
      └ providers.py  four wire formats → one event shape
          └ keystore.py  saved keys in the OS keyring, when there is one
  └ attacca.py     a hosted agent's turn, and the tools it calls back for
      └ zyris.py    the websocket both ways, on a reader thread of its own
          └ sse.py    server-sent events, read as they arrive
          └ atomic.py crash-safe writes
  └ config.py     every setting and its default, the saved overrides read
                  over them (imports only atomic and paths)
  └ systemprompt.py  the prompt text, both protocol variants
      └ toolspec.py  the tool table (stdlib only, imports nothing local)
```

| File | Owns | Do **not** put here |
| :--- | :--- | :--- |
| `app.py` | The REPL, slash commands, session save/rename, prompt refresh | Anything a tool does |
| `llm_client.py` | The turn loop, stream filtering, tool-call parsing and repair | Provider wire formats |
| `providers.py` | HTTP, streaming, per-vendor tool encoding, saved connection | Anything about *which* tools exist |
| `toolspec.py` | Names, descriptions, parameters, both schema renderings | Handlers, imports of other modules |
| `tools.py` | Handlers, dispatch, approval prompts, the hashline anchor (5.12) | Tool descriptions - those are in `toolspec` |
| `systemprompt.py` | Prompt text; `tool_rules(native)` shared with `subagent` | A second copy of anything |
| `deepthink.py` | Stage list, stage instructions, stage gating, when the chain repeats | Tool logic |
| `subagent.py` | The sub-agent's own loop and prompt, the model it runs on, the `SUBAGENT_MODELS` block | A second protocol |
| `worktree.py` | Making the worktree and branch an isolated sub-agent works in, and putting it away: the branch kept only when something is on it | Running the sub-agent - `subagent.run` moves the working directory there and back |
| `background.py` | Jobs `run_cmd` and `spawn_agent` started with `background` (`Job`, `AgentJob`): draining their output, their state, and the queue of ended ones the model has yet to hear about (`take_finished`) | When the model hears it - `chat_turn` mid-turn, `app` at the prompt |
| `scheduler.py` | The `/loop` and `/schedule` tasks: reading an interval or a time, what is due, and moving a loop on. Stdlib only, importing nothing local | Typing the line - `app._maybe_task_turn` does, only into an empty prompt |
| `git_ops.py` | Commit, undo, diff. Never raises | Anything not about git |
| `verify.py` | Which check a project declares, running it, and the wording of a failure | When to run it or how many times - that is `chat_turn` |
| `channel.py` | Who else is running here, what they said, what they hold | Anything about one conversation |
| `qr.py` | Byte-mode QR encoding and the half-block drawing of it. Nothing about the remote | What the link *is* - `remote.urls` decides that |
| `remote.py` | The HTTP server, the token, the transcript mirrored off `sys.stdout`, and the question that follows the driver | Anything about *what* is being approved - it carries the question, it does not read it |
| `keystore.py` | The OS keyring as a home for saved keys: whether one is usable, one entry per provider and home. Imports `keyring` only when used | Deciding what to store - `providers.save_state` does, and keeps the file as the fallback |
| `zyris.py` | The Zyris wire: framing, the handshake, calls both ways, streams and credit, reconnecting. Imports `websockets`/`msgpack` only when used | Anything about Attacca - it is one deployment of the protocol |
| `attacca.py` | Pairing, the announced capability, the session, and the turn: segments for `stream_reply`, calls served through `dispatch_tool` | A second dispatcher - every call goes through `dispatch_tool` |
| `context.py` | Token estimate, trimming, compression, and folding the token history into turns | |
| `session.py` | Session files, the directory each was worked in, long-term memory, and the block the important ones make (5.15) | Where that block is put - `app` composes |
| `notes.py` | A project's markdown notes: where they live, the five tools over them, and the block of titles (5.16) | What counts as a project - `channel.workspace` answers that |
| `images.py` | Recognising an image, resizing one too big for an API, and the base64 a provider sends (5.17) | The four wire shapes - `providers` builds those |
| `mentions.py` | `@path` in a typed message: what it names, and what it attaches | Printing - the caller does that |
| `permissions.py` | Rule loading and the allow/deny/ask decision | |
| `hooks.py` | `hooks.json`, a trusted `.hooks.json`, and Claude Code's hooks (its settings files, plugins): which hook matches a call, running it with the call on stdin and no provider keys - Claude's exec form (`args`) directly, its shell form in `sh`, or Git Bash / PowerShell on Windows - and `turn_end` | Where in a call they run - that is `dispatch_tool` |
| `trust.py` | Which project files (`.mcp.json`, `.permissions.json`, hooks, agent files) and which plugins (by name, version and folder) the person trusted: a file's yes kept in the home against its sha256, a no for the session; a plugin's answer kept either way | Asking - `app._settle_trust` does, as one checklist, before any of them is read |
| `claudecompat.py` | Claude Code's vocabulary - tool names, argument names, hook matchers - both ways. Imports nothing local | Reading a Claude Code file - each caller reads its own |
| `claudesetup.py` | Claude Code's own skills (`~/.claude/skills`, a project's `.claude/skills`) and `claude mcp add` servers (`~/.claude.json`): which apply here, which were answered about, and which are gone from Claude Code | Asking - `app._settle_trust` does; loading - `skills` and `mcp_client` do |
| `plugins.py` | Which plugins there are (Claude Code's installed ones with `CLAUDE_COMPAT`, `/plugin add` folders), which are on, and the folders each adds | Asking - `app._settle_trust` does |
| `agents.py` | Agent files (`.aetheris/agents`, `.claude/agents`, the home's, plugins'): name, description, tools, model, prompt | Running one - `subagent` does |
| `sandbox.py` | Wrapping what the model runs in bubblewrap, `sandbox-exec` or a low-integrity token, and the session's scratch directory | Whether a command may run at all - `permissions` decides |
| `winsandbox.py` | The Windows token and the low labels on writable directories, put back after a crash. Over ctypes | |
| `vault.py` | Secrets: `.env` values anywhere in the project and credential files (project and home) kept out of what the model reads, in every listable form; `.env` values filled back in by the harness where they run; the calls `SECRET_USE` refused, for `/secrets` | |
| `mcp_oauth.py` | The MCP authorization flow (discovery, registration, PKCE), the stored tokens and `${user_config.*}` keys, and the pasted callback where no browser can open | Connecting - `mcp_client` asks it for a header |
| `shell_session.py` | Live commands, waiting-vs-busy detection | |
| `vm.py` | The scratch Python process: its wire protocol, its ceilings, and restarting it after it dies | How the result is worded - that is `tools.handle_run_python` |
| `mcp_client.py` | MCP transports, JSON-RPC, MCP tool schemas, which servers are described now | Whether the *built-in* tools are shown - that is `toolspec` |
| `symbols.py` | `find_symbol`'s project-wide table: definitions per file, cached on mtime and size, and identifier references | Parsing or what a definition is - that is `tools._walk_skeleton`, shared with `get_code_skeleton` |
| `netguard.py` | Whether an unapproved request may go to an address: public only, resolved, at every redirect | Asking - a request that may go anywhere is `call_api`'s, which asks |
| `websearch.py` | Retrieval, extraction, BM25 reranking | |
| `skills.py` | Skill discovery and loading | |
| `commands.py` | The person's own slash commands: which files are commands, and the message one expands to | Which names are built in - `tui.reserved_names` says |
| `tui.py` / `renderer.py` | Terminal chrome and markdown | Decisions |
| `screen.py` | The ledger of printed rows, selection by block, the clipboard (5.19) | Reading the terminal - it is told what was printed, never asks |
| `promptkeys.py` | The prompt's paste placeholder, mouse reports, and Ctrl+O | What a row *is* - `screen` knows that |
| `transcript.py` | The last turn recorded whole - thinking, arguments, results - and printing it for Ctrl+O | The conversation history - thinking never goes there |
| `events.py` | The `stream-json` event sink: who is listening, and sending one event | Writing it out - `app._headless` does |
| `update.py` | Asking PyPI for the newest version, once a day, and `/update` | Installing without a yes |
| `atomic.py`, `sse.py`, `paths.py` | One job each. Stdlib only, importing nothing local. `paths` also owns the two names derived from something that was not chosen to be a filename: `safe_name` and `workspace_slug` | |
| `terms.py` | What the harness does to this machine, asked once before it does it | |
| `picker.py` | The arrow-key picker: `get_user_input`'s questions and the trust checklist. `Picker` takes key names and knows no terminal | Asking the old way - each caller falls back when it cannot be shown |
| `modes.py` | The permission mode (manual, plan, accept-edits, deepthink, auto) as a combination of settings, and Shift+Tab | Storing it - the settings are the storage |
| `connect.py` | `/connect`: picking a provider and a model, keys typed as `****` | The wire - that is `providers` |
| `doctor.py` | `/doctor`'s checks (`CHECKS`); read-only, and a check that throws is a `fail` line | Fixing anything |
| `checkpoint.py` | File snapshots for `/undo` where there is no commit to take back | Git's own undo - that is `git_ops` |
| `rewind.py` | `/rewind`: a snapshot of the history at each typed message | |
| `todos.py` | `update_todos`' list, kept with the session, and the reminder added to what is sent | The stored history - the reminder never goes there |
| `notebook.py` | `read_notebook` and `edit_notebook`: cells as code, the JSON written by the harness | Approval and `/undo` - the file tools' path does both |
| `diagnostics.py` | A linter on the one file a tool just wrote (ruff, else a syntax check) | The suite - that is `verify` |
| `lsp.py` | Plugins' language servers: the stdio client, which server takes a file, the new diagnostics a write caused (handed over before the next request, as Claude Code does), and the `lsp` tool's nine operations in Claude Code's wording | Reading and validating `lspServers` - that is `plugins.lsp_servers` |
| `toolspin.py` | The spinner while a tool runs, stopped by the tool's own first output | |
| `statusline.py` | The person's status line command, run off the prompt's thread | |
| `clipimage.py` | A copied picture from the clipboard, saved as a PNG for the next message | Pasting text - `promptkeys` does |
| `__main__.py` | `python -m aetheris` | |

---

## 7. Deepthink

`deepthink.run(messages)` replaces one `chat_turn` with six, each preceded by a
stage instruction appended as a user message. All six share the one
conversation.

```
1 plan     read, decide, change nothing        edits = False
2 check    argue against the plan               edits = False
3 build    carry it out                         edits = True
4 review   read the real git diff, list faults  edits = False
5 revise   fix what stage 4 listed              edits = True
6 verify   run it, check it against the plan    edits = True
```

**4 and 5 are separate on purpose.** Review used to fix what it found, and a
stage that may fix stops looking once it has something to fix - the rest of its
own list went unread. Review is read-only now and its output is a numbered list;
revise works through that list and is told not to widen it. If the list is
empty, revise changes nothing and says so.

**The chain can start itself over.** When stage 6 reports the work unfinished -
`MORE_MARKER` on its last line, or `_needs_another_pass` reading that report back
in one short call - `run` recurses with `pass_number + 1` and the six stages run
again from stage 1. Not from the middle: what is left after a failed pass is a
different piece of work, and stage 1 is what plans it. The recursion is bounded
twice over - `config.DEEPTHINK_MAX_PASSES` (3) is the hard ceiling, and
`CARRY_OVER` tells the next pass to end with `STOP_MARKER` if the report named
nothing left, so a pass with no work in it costs one turn rather than six. The
two gates lean opposite ways on purpose: `_needs_building` treats anything
unclear as work to do, `_needs_another_pass` treats anything unclear as finished,
because a chain that restarts itself on a maybe does not terminate.

Five mechanisms make it more than a prompt:

- **`config.DEEPTHINK_READONLY`** is set for every stage with `edits = False` -
  1, 2 and 4 - and `dispatch_tool` refuses anything in `tools._CHANGES_THINGS`.
  Asking a model to hold off does not hold it off; a 4B model tried to edit
  fifteen times before this existed. Adding a stage does not need this rewired:
  the flag is `not stage.edits`.
- **Stage 4 is handed `git_ops.diff_since(sha)`**, the real patch, not a request
  to recall what it changed. Without git it is told to re-read the files.
- **Stage 6 is pointed back at the plan**, item by item, not just at the
  request. Code that runs and is not what was agreed is still not finished.
- **`_report_checks`** counts the commands stage 6 actually ran and prints the
  truth after the model's summary (invariant 5.10).
- **`run(messages, pass_number)`** is one function calling itself, so a repeat
  pass is the same six stages with the same gating rather than a second code
  path that would drift from the first.

Two early exits: a plan with nothing to build ends the chain after stage 1
(`_needs_building`, which believes the `NO_PLAN_NEEDED` marker for free and
otherwise asks one short question about the plan text); a build that changed
nothing ends it at stage 4 rather than reviewing work that never happened.

---

## 7a. Auto-verify

`verify.py` decides *what* the check is and runs it; `chat_turn` decides *when*
and *how often*. That split is the whole design, and each half is uninteresting
on its own.

```
dispatch_tool  →  verify.note_written(paths)     # a set, per turn
chat_turn      →  verify.run_pending()           # once, after the whole reply
                  ok      → nothing, unless it had been failing
                  not ok  → verify.failure_message(report) appended as a message
                  3 in a row → verify.gave_up_message(), and off for this turn
```

- **The check is chosen by the written file's extension**, not by the first
  marker found. A repository with both a `pyproject.toml` and a `package.json`
  runs pytest for a `.py` file and npm for a `.ts` one, with no precedence rule
  to get wrong.
- **Nothing is invented.** A marker file has to exist, the runner has to be
  installed, and `npm test` has to be a real script rather than the placeholder
  `npm init` writes. `_why_not` is asked once per project and the answer cached
  in `_off` - it is a fact about the machine, and probing costs a subprocess.
- **The marker search stops at the git working tree.** A `package.json` in a
  parent directory belongs to somebody else's project.
- **`ok is None` is not a failure.** A timeout or a runner that would not start
  is never shown to the model - it says nothing about the code that was just
  written - and it puts that project in `_off` rather than costing the same
  wait after every edit. `/autoverify on` calls `verify.reset()` to try again.
- **`clear()` runs at the top of `chat_turn`, and only at depth 0.** A
  sub-agent runs inside one of its parent's tool calls; clearing there would
  throw away the parent's pending check.

`MAX_VERIFY_FAILURES` lives in `llm_client` beside `MAX_REFUSALS_IN_A_ROW`, for
the same reason: past three, another round is not converging. It counts *the
same* failure, not failures - a turn that starts with a red tree burns two of
its three lives on problems the model did not cause, which is what happened in
the run this rule came from. A failure whose text differs is progress and
starts the budget again; `MAX_TOOL_CALLS` still bounds the turn either way -
except under `-p`, where nobody can answer it and `--max-turns`
(`llm_client.MAX_REQUESTS`, counted across the run) is the only ceiling.

`/tdd` is the other half of the same loop. It holds `deny` rules for
`verify.TEST_PATTERNS` in `permissions` (`hold` / `release`, memory only, never
a file) for exactly one turn, released in the turn loop's `finally` so an error
or a Ctrl-C cannot leave a project locked. `config.TDD_LOCK` says it is armed;
`TDD_VERIFY_FAILURES` gives the loop a longer budget while it is. Enforcement
is `dispatch_tool` step 5, unchanged - the mode adds no new gate, it writes
rules for the gate that is already there. `run_cmd` is outside it for the same
reason it is outside the channel's claims: what a shell command writes is not
knowable from the call.

This does not replace deepthink's stage 6, and the overlap is deliberate. Stage
6 asks a different question - whether what runs is what was *planned* - and it
runs the suite itself through `run_cmd`, which is what `_report_checks` counts
(5.10). Auto-verify only ever answers "does it still pass", which is worth
knowing at stage 3 rather than three stages later.

---

## 8. The agent channel

`channel.py`. Several harnesses run in one project at once - that is how people
use this - and every one of them is its own process, so nothing in a
conversation can tell you the others exist. Two of them read the same file, both
write, and the second write throws the first one's work away with nothing on
either screen to say so.

One JSON file per workspace, in `~/.aetheris/channel/`, holds three things:

```
agents    who is running here: id (a1, a2, ...), pid, model, what they are on
messages  what they have said, and two read cursors per agent
claims    which file each of them is in the middle of changing
```

**The workspace is the git working tree**, falling back to the working
directory. A terminal opened in `src/` and one opened at the top are working on
the same thing and have to see each other, and `git rev-parse` is the only thing
on the machine that already knows where a project ends.

**The board is not in the project.** It is a note about who is running right
now, not something to commit, and a directory appearing inside somebody's
repository the first time they open two terminals would be a rude surprise.
Invariant 5.7a is not broken by this: what lives with a project is its
*configuration*, and this is not that.

**Two cursors per agent, because a message has two audiences.** `read` is the
model's: `app.py` calls `turn_note()` before each turn and appends what came
back as a user message, ahead of the line the person typed, so the request stays
last. `shown` is the person's: `_watch_channel` polls while the prompt is
waiting and prints arrivals *above* it through `patch_stdout`. Without that
second one, a question asked of an idle terminal sits unread until somebody
presses Enter - which is exactly the terminal you most need to reach.

**The model's cursor is also read from inside the turn.** Once per pass of the
tool loop, `chat_turn` asks for `turn_note(mid_turn=True)` and appends it before
the next request. The top of the turn is not often enough: the turn is where the
time goes - twenty tool calls is minutes - and a message delivered only at the
next one waits for the person to type again. "I am holding parser.py" read after
the file was written over is the message the board exists to prevent.

Three details make that safe rather than merely eager. It is skipped on the
first pass, where `app.py` has just put the board's messages in *ahead* of the
line the person typed so the request stays last, and appending would undo
exactly that. It is skipped for a sub-agent (`SUBAGENT_DEPTH`), which is
somebody's errand and has no standing to answer the room. And the wording
differs: a note arriving mid-turn tells the model to answer and to respect a
claim it has just been told about, but to carry on with the job it is in the
middle of - it is news, not a new request.

`chat_turn` beats on the same pass, with no label. Nothing else says this agent
is alive while a long turn runs, and an agent presumed gone (`CHANNEL_STALE`)
has its claims dropped - the files it is in the middle of writing, while it
writes them. `heartbeat("")` is therefore a keepalive and not a rename: an empty
label leaves `_last_label` alone, or the loop and the prompt would clear each
other's and write the board on every beat.

A question asked mid-turn is chased by the same end-of-turn nudge as one asked
at the top of it - `turn_note` records the sender in `_asked_by` whenever it is
read, so the two arrive at the same place.

**And an idle prompt is exited, not waited on.** `app._maybe_auto_turn`. The
mid-turn delivery above covers a session that is *working*; a session sitting at
its prompt is the opposite problem and the worse one, because a message put into
its context is put into nothing until a person comes back and types. So the
watcher calls `prompt_app.exit(result=...)` and `prompt_async` returns a line
nobody typed. `_auto_woke` distinguishes it from a real one on the way out of
`_read_line`.

The result is deliberately *not* the message. The message is already going in
ahead of it, through `turn_note` and the model's own cursor; what the synthesised
line adds is the part a typed line carries and a delivered message does not -
that an answer is wanted now, and how far the turn may go ("do what they asked
only where it concerns files you are holding, then stop").

Four bounds, and they are the design:

| Bound | Why |
|:---|:---|
| Direct messages only (`channel.is_direct`) | A broadcast is news; six agents would all wake and answer the same one |
| Empty input buffer only | A half-typed line is that person's, and exiting the prompt would discard it unseen |
| `CHANNEL_AUTO_TURN_MAX` per human line | Two idle agents are a loop, and on a hosted model a loop costs money all night |
| `prompt_toolkit` only | `input()` cannot be interrupted; without it the message waits for the next Enter, as before |

`_auto_asked_by` holds a question across the one boundary where it would
otherwise be lost: arrivals are drained just *before* the prompt opens, when
there is no running application to exit out of, so a message that landed between
the last turn ending and this prompt opening is queued there and fired by the
watcher's first poll.

**Talking is measured against working.** `channel.note_tool`, called from
`dispatch_tool` past every refusal, sets `_worked` for any tool that is not
`list_agents` or `send_agent_message` and clears every talk streak. That one
signal answers two questions that turned out to be the same question.

The failure it exists for is not hypothetical. Two 4B models on one job spent
the whole run handing it back and forth - *could you test it?* / *yes, could you
test it?* - neither running anything, both recording that the other was on it.
Replying is one tool call and doing the job is twenty, so the loop is the cheap
path, and a model told to answer its messages has been told to take it.

- `handle_send_agent_message` refuses after `CHANNEL_MAX_IDLE_REPLIES` messages
  to one peer with nothing done between them. `[System]`, so §4's refusal
  counter ends a turn that keeps knocking. `0` disables it.
- `app._auto_turns` counts only auto-turns that came back with nothing done -
  `_read_line` reads `channel.worked()` before opening the next prompt and
  refills the budget if the turn did anything. That is what makes
  `CHANNEL_AUTO_TURN_MAX = 0` (no ceiling, as in `MAX_TOOL_CALLS`) a sane thing
  to set: unbounded *work* is fine, unbounded *chat* is what costs money.

`app` calls `channel.reset_work()` as each turn begins, so the reckoning is
per-turn. The note's wording carries the same instruction - *if they asked you
to do something, DO IT yourself; never say something is done that you have not
done* - but the wording is the hint and the refusal is the mechanism, in that
order, as everywhere else here.

**Drift, which is a different failure from the loop.** The loop was *neither
agent does the work*. Drift is *both of them do work, on the wrong thing* - a
suggestion, a counter-suggestion, and two agents solving a problem nobody asked
for. It has three causes and each gets a mechanism, because none of them is
fixable by wording alone.

| Cause | Mechanism |
|:---|:---|
| A peer's message arrives as `role: "user"` - the flat history (§3) has no role meaning "another agent" - and mid-turn it is the *newest* message. Same badge as the person's request, later in the list, so the peer becomes the user. | `channel._job` + the anchor `turn_note` ends every note on. `app` sets it from each human line and, crucially, **not** when `_auto_woke` - letting a peer's question install itself as the job is the drift, mechanised. |
| `MAX_TEXT` was 2000 characters, which is room to negotiate the problem instead of solving it. | 250. A physical limit, not an instruction. |
| Nothing anywhere said what the joint goal was, so drift was unmeasurable and therefore uncorrectable. | `channel.plan_note()` - see below. |

**`send_agent_message` takes a `kind`.** `channel.KINDS`: question, answer,
claim, release, done, warn. Coordination is always about something on disk, so
no kind means "let us rethink the parser", and that absence is the mechanism -
a model made to classify its own move has nowhere to put a design debate.
`channel.NEEDS_PATH` requires claim, release, question and warn to name a file.
That last rule carries the most weight, and `question` is tightened further by
`channel.mentions_held_file`: it must name a file that another agent currently
*holds*. Naming a file alone was the first version and it did not survive
contact - two gemma4:e4b instances both sent "who should run and test
server.js?", a delegation wearing a filename, and it passed. The claim system
supplies the sharper test: you never have to ask permission to touch a free
file, because writing takes the claim for you and a held file refuses your write
by name. So a question about an unclaimed file asks for something that could not
have been denied, and a question about no file is a `list_agents` query. Neither
is coordination. A fileless `question` gets a `[System]` refusal naming it as delegation,
pointing at `list_agents` for who-holds-what, and at `AUTO_VERIFY` for the
specific case that started all this - asking another agent to test your work
asks for something the harness already does after every edit. An unknown or
missing kind is `[Error]`, not `[System]`: the call was malformed and remaking
it correctly is exactly what should happen next. `/agents say` posts with no
kind, because a person is not what this guards against.

> The parameter order in `toolspec` is load-bearing. `_run_tool` calls
> `handler(*tool.bind(arguments))` - **positional** - so a spec listing its
> parameters in a different order from the function hands every argument to the
> one next door. `_check_registry` compares parameter *counts* and cannot see
> it; names cannot be compared either, since thirteen tools deliberately differ
> (`id` → `memory_id`). `tests/test_registry.py` pins this tool's order
> explicitly instead.

`channel.wakes(entry)` is the kinds' second job: question, claim, release and
warn mean somebody is blocked or about to be, so they may start a turn on an
idle terminal; `done` is news, and waking an unattended terminal to read news is
how it ends up holding a conversation. A missing kind wakes - that is a person
on `/agents say`.

`answer` wakes **only the agent that asked** - `channel._asked_of`, the mirror
of `_asked_by`, filled by `note_message` when a `question` goes to one named
agent and emptied in `turn_note` when the reply reaches the model. This was
found by running it: with every answer classed as news, a2 asked a1 about
`server.js`, a1 answered, and a2 slept through the reply and left. The reply to
your own question is not information; it is what you stopped for.

**The shared plan is a note, not a board field.** `channel.plan_note()`.
`notes.project_dir()` is keyed by `channel.workspace()` (`notes.py:64`) - the
very function the board is filed under - so every agent that can see another on
the board is already reading the same notes, and their titles are already in
every system prompt. A `goal` field on the board would be a second answer to
"what are we all doing", waiting to disagree with the first. `notes` imports
`channel` for `workspace()`, so `plan_note` imports `notes` *inside the
function*; the dependency only goes one way at import time. `/agents plan [text]`
reads and writes it.

**Clearing.** `channel.clear_messages(kind)` - `dm`, `everyone`, or everything
including the board's own arrival notices. Reached only from `/agents clear`,
never from a tool, for the same reason as `force_release`: the board is shared,
so clearing it clears it for every agent in the project, and the person at the
keyboard is the only one who can see every terminal. Clearing direct messages
drops `_asked_by` with them - a question nobody can read any more is not still
outstanding.

**The agent's own id is in the system prompt.** `channel.prompt_section()`,
composed in `app._compose_system_prompt` alongside memory and notes. `main`
calls `_refresh_system_prompt` once, straight after `channel.join`, while
nothing has been sent - the first prompt was built before this session had an
id. Everything else about the
board is a tool call away; an id is the one fact with no question that returns
it, and without it `a1, are you done with parser.py?` is addressed to a name the
model has never been given.

**What reaches a screen is not what another process wrote.** Two halves. A
message has its control characters stripped on the way *onto* the board
(`channel._clean`, keeping tab and newline), because it is printed straight onto
another terminal above a prompt somebody is typing at, and an escape sequence
there would move their cursor from another process entirely. And the prompt is
patched with `patch_stdout(raw=True)`: the default routes printed text through
`Output.write()`, documented as "removes vt100 escape codes" and implemented as
`data.replace("\x1b", "?")`, which is what turned an arrival into a literal
`?[38;2;211;134;155m✉ a2 joined this workspace` on screen. Raw is safe here
precisely because of the first half.

Nothing is pushed on a quiet turn. A roster repeated every turn would cost
context in every solo session; what is pushed is what changed - an arrival, a
departure, something said - and `list_agents` is there for the model that wants
to look.

**Claims are the part that actually works.** See 5.11. `dispatch_tool` reads
`_WRITES_FILES` - the same table auto-commit reads - so a file tool is covered
here the moment it is added there. `run_cmd` is not covered and cannot be: what
a shell command touches is not knowable from the call, and a lock that reads as
protection while protecting nothing is worse than none.

Four things keep a claim from becoming a deadlock:

- it dies with the process (`leave`, and a pid check for the ones that are
  killed outright);
- it expires - `CHANNEL_CLAIM_TTL` for an explicit one, the much shorter
  `CHANNEL_WRITE_TTL` for one taken automatically by writing;
- the refusal is `[System]`, so an agent that keeps retrying ends its turn after
  three attempts (§4) instead of spending the whole budget on a closed door;
- `/agents release <path>` overrules it. That is `force_release`, and no tool
  reaches it: the person is the only one here who can see both terminals.

**Concurrency.** Every change is a locked read-modify-write, and the write goes
through `atomic.py`. The lock is an `O_EXCL` file, broken when its holder has
clearly died, and *given up on* after `_LOCK_WAIT` - a lost message is a bad
afternoon; a harness that stops responding at the prompt because another one
died holding a lock is a worse one. `tests/test_channel.py` runs six real
processes at the board to check that giving up that easily still loses nothing.

---

## 8a. The Python VM

`vm.py`, behind the `run_python` tool. One `python` process is kept alive beside
the harness with its globals intact, so the model can work something out in
steps instead of guessing at it - which is the whole point for a 4B model, and
the reason this is not simply `run_cmd python3 -c "..."`. `docs/running-commands.md` has the
four differences that matter; this is how it is wired.

```
parent (vm.Kernel)                   kernel (vm._DRIVER, written to disk and run)
------------------                   -------------------------------------------
stdin pipe   -- one JSON line -->    read from a dup of fd 0
                                     fd 0 itself is /dev/null
stdout pipe  <- one JSON line ---    written to a dup of fd 1
                                     fd 1 and fd 2 are the capture file
capture file <-------------------    everything the code prints
read from the offset we left at
```

**The dups are the design.** Redirecting the capture at the file-descriptor
level rather than swapping `sys.stdout` means output from a C extension or a
subprocess is caught too, and - the part that actually broke first - code that
reads stdin cannot eat the next request, and a `print` cannot be mistaken for a
reply. The protocol and the output travel on channels that cannot touch.

**A trailing expression is answered.** `2 ** 10` alone prints nothing under
`python -c`, and a model told it has a calculator stops believing it after one
try. `_run` splits the last `ast.Expr` off the module, `exec`s the rest and
`eval`s that, and the kernel's own frames are stripped off any traceback -
`_below_kernel` - so the model sees only lines it wrote.

**Dying is a reported outcome, not an error.** `run()` returns `timeout` or
`crashed` as separate keys from `error`, because those two mean the namespace is
gone. The handler turns each into a result that says so; a model told only "that
failed" goes on referring to variables that no longer exist.

**It is isolation from mistakes, not a sandbox**, and nothing in the code or the
prose pretends otherwise. The code runs as the user. That is why `run_python` is
in `tools._CHANGES_THINGS` alongside `run_cmd` - what a snippet touches is no
more knowable from the call than what a shell command touches - and why it still
asks. What the separate process buys is that a runaway loop or a 40GB allocation
takes down the scratch process and not the harness.

**`_limiter` captures its values in the parent.** A `preexec_fn` runs between
fork and exec, in a process holding the parent's threads' locks and none of its
threads; importing a module or reading `config` there can deadlock. RLIMIT_CPU
is deliberately absent: it counts CPU seconds over the whole life of a process
that is meant to live for the whole session, so a limit sized for one call would
kill a healthy kernel after twenty of them. A loop that will not end is a
wall-clock problem and `Kernel.run` handles it as one.

**And the rlimits are the optimisation, not the guarantee.** The wall clock is
what contains a runaway; RLIMIT_AS is what turns an over-large allocation into
a `MemoryError` the model can read instead of a killed process. Only Linux
gives it: Darwin accepts the same `setrlimit` call and does not enforce it, and
Windows has no `resource` module at all. This was written as "POSIX only",
which is what `resource` being importable means and not what the platform then
does with it - macOS CI is what told the difference, and `test_vm.py` now
asserts what each platform actually provides rather than what was asked for.

**The scratch directory is the person's, not the project's** (5.7a):
`~/.aetheris/vm`, and the process runs there, so a stray write lands in the
scratchpad instead of the repository and never in an auto-commit. The working
directory is on the child's `PYTHONPATH` so project code can be imported and
tried, with `PYTHONDONTWRITEBYTECODE` set so importing it leaves no
`__pycache__` behind in somebody's `git status`.

---

## 8c. Remote control

`remote.py`, behind `/remote`. One HTTP server on this machine, and what is on
the other side of it is not a view of the session but the session itself: the
link types lines into the prompt `app.main` is already sitting at.

```
  the browser                 this process
  ───────────                 ────────────
  GET  /            ←  one HTML file, no network, token in the URL
  GET  /state?wait  ←  held open on a Condition until there is something:
                       new lines, a question, a change of busy
  POST /say         →  a line, onto the queue `_read_line` races against
  POST /answer      →  the answer `ask()` is blocked waiting for
```

**The transcript is a tee, not a second rendering.** `ensure_mirror` wraps
`sys.stdout`, so what the remote reads is what the terminal printed - one
rendering, two places, and no second copy of the formatting to keep in step.
It is installed at the top of every prompt rather than once, because
`prompt_toolkit`'s `patch_stdout` replaces `sys.stdout` while a prompt is open
and puts the original back afterwards; a tee installed underneath that is a
tee that disappears. Lines go through `vault.redact` on the way in.

**A line typed there is a line typed here.** `_typed_or_remote` runs the
prompt and a watcher on the queue as two tasks and takes whichever finishes
first, cancelling the other. The remote winning costs whatever was half-typed
at the keyboard, which is the right way round: the person who can see that
happen is the one at the keyboard.

**The question follows the driver.** Every blocking question in the harness
goes through `tui.ask_the_driver`, which asks `remote.driven()` - did the line
being worked on come from the remote? - and puts the question wherever that
person is. `_approval_prompt`, `get_input`, `submit_plan_for_approval` and
`connect._ask` all reach it; `connect` passes its numbered list along as
choices, so `/model` on a phone is a list of buttons rather than a prompt
nobody can see. Its one `keyboard_only=True` is the API key, which does not go
over plain HTTP whoever is driving. `ask` blocks the main thread on the same `Condition` the server's
threads notify, so an answer from a phone returns *into* the tool call that
was waiting for a keystroke. No answer inside `REMOTE_ASK_TIMEOUT` returns
`""`, and every caller reads that as a no.

**What guards it**, in the order `_refusal` applies it:

1. the `Host` header must name this machine - a page elsewhere that resolved
   its own name to `127.0.0.1` does not get to spend a guess;
2. the address must not be shut out - `REMOTE_MAX_BAD_TOKENS` wrong ones costs
   it `REMOTE_LOCKOUT` seconds;
3. the token must match, `compare_digest`, `token_urlsafe(16)` on loopback and
   `(32)` where other machines can reach it. It is made at `start()` and never
   written to disk: no setting holds it, which is the point;
4. where `pairing_required()` says so - by default, on an address other
   machines can reach - the request must also carry a session key, and the only
   way to get one is to send back six digits that were printed on *this
   terminal*. `/` and `/pair` are the two paths exempt, because the page is
   what asks for the code and cannot ask if it cannot load. The code lives two minutes, survives three wrong
   guesses, and is bound to the address that asked for it.

That fourth gate is the one that answers "somebody else is on this network".
The token has to cross it to reach the phone; the terminal does not, so a code
that only appears there is a factor the wire never carried. `_sessions` holds
the keys, per address, and dies with the door - `/remote forget` empties it
without closing anything.

A wrong token, a new address and every pairing attempt each leave a line in
`_notices`, drained at the prompt by `_show_remote_notices` - never printed
from a handler thread, for the same reason the channel's messages are not. `stop()` forgets the addresses with
the door; they were only ever there to be told about.

There is no TLS and no account here on purpose. Over `lan` this is plain HTTP
on a network you are choosing to trust, and everything else is `ssh -L`, which
is somebody else's audited code.

**Settings take effect on the door that is open.** `reconfigure()` is called
after any `/set REMOTE_*`: a changed host or port stops and restarts the server
(a new token, and the caller prints the new link), and a changed `REMOTE_LINES`
resizes the ring in place. A setting that needs the feature turned off and on
again to mean anything is a setting that reads as broken.

**Two things Windows does differently.** A line printed while a prompt is open
goes out through prompt_toolkit's console writer there, not to a terminal
interpreting escapes, so raw ANSI arrives as `?[38;2;…m` on screen -
`app._print_above` hands it over as `ANSI(...)` instead, and everything that
prints above a prompt (the channel's messages, the remote's notices, the echo
of a remotely typed line) goes through it. And a connection torn down
mid-request raises there where it does not elsewhere, which `socketserver`
answers with a traceback into the middle of the conversation; `_Server.
handle_error` swallows every `OSError` and turns anything else into one line at
the prompt.

`stop()` is called from the main thread and never from a handler - `shutdown`
waits for the serving loop a handler is running inside - and it drops the tee,
the token and the queue together.

---

## 8d. Attacca

`attacca.py` and `zyris.py`, behind `/connect attacca`. Every other provider is
a model that `chat_turn` drives. Attacca is an agent loop of its own on another
machine, so for it `app` skips `chat_turn` - and `manage_context`, `deepthink`
and the auto-title, all of which ask a model this end drives - and calls
`attacca.run_turn` instead. What stays here is everything that touches this
machine.

```
 main thread                                   reader thread (zyris.Link)
 app → attacca.run_turn                        recv() → envelope / chunk
   send_message  ───────────────────────────▶  ·
   stream_reply(messages)                      · res/err → the waiting call
     └ AttaccaProvider.stream → _segment  ◀──  · stream items → Stream queue
          deltas → {"text"} {"thinking"}       · inbound req → Link.inbox
          ends at: a call for this machine,
                   a line to print, the end
   serve(request) → tools.dispatch_tool  ───▶  · res → the far end
   (loop until the turn ends)
```

**Why the socket has its own thread.** A tool runs on the main thread because
that is where `ask_the_driver` reads a keyboard, and an approval prompt waits
on a person for as long as they like. attacca.cc closes a connection that
stops answering pings after 45 seconds. So one thread reads the socket and
never waits on anyone, and hands what it reads over through queues. Only that
thread calls `recv()` - the sync `websockets` client allows exactly one.

**A turn is segments.** `stream_reply` is reused as it is - spinner, markdown,
reasoning, TPS - by giving it a "stream" that is one segment of the turn. A
segment ends wherever the agent wants something other than more text: a call
into this machine, which `run_turn` serves and then streams the next segment,
or a line about a tool that ran on Attacca. Segments carry no token counts, and
`stream_reply` records and prints nothing for a reply nobody counted; the
session's cost is reported once, from `session_usage`.

**When a turn has ended** is the edge from `running: true` to `running: false`
- never a `false` on its own. attacca.cc sends the session's state the moment
a stream opens, which is `false` before the message has gone in, and reading
that as the end ended live check #2 before its first word. The turn is armed by
a `running: true` or by this message's own `chat_user` event. A session
already running a turn - one started from the web app - is waited out first,
because posting into it would race its end.

**Events are rewritten in place.** attacca.cc writes an event and then
rewrites it: a `tool_call` gets its result, a `thinking` block its title, a
`work_summary` its heading, a `subagent_update` its ending - and each rewrite
arrives again with the same id. `Turn.shown` keeps what was last drawn for each
one, so only a change draws. The titles come from a side model after the block
is read, and the last ones land after `running: false` (live check #4:
0.35s), so `_late_titles` keeps reading for up to `LATE_TITLES` seconds while
one is still owed.

**A question is answered inside its turn.** Attacca's `question` tool waits on
the server for the person's next message, inside the running turn - and the
prompt here does not come back until the turn ends. So a pending `question`
event ends the segment, `answer` asks each step through `ask_the_driver` (the
remote included), and the answer is sent mid-turn with its question. One
whose waiter gave up (`status: "timeout"`, or `run_in_background`) is printed
instead, and the next message at the prompt answers it.

**Plan mode is a job.** The protocol has one way into Attacca's plan mode:
`create_job` with `plan_mode`, which needs `jobs:write`. So with `/planmode`
on, `run_turn` does not `send_message`: `_plan_job` creates the job, the job's
`session_id` becomes `config.ATTACCA_SESSION`, and the stream is opened with
`after: 0` - the turn began when the job did, so it is read from the session's
first event rather than from now, and `_drive` is handed `None` for the line
it would otherwise send. A job takes no preamble, so `_preamble` rides under
the message (`PLAN_CONTEXT`). `config.ATTACCA_JOB` marks the session as a
job's, saved with it: while it is set a message goes to that session instead
of starting a second job. `plans_here` reads the grant off `me`; without the
scope `app` falls back to the local `[System Note: PLAN MODE …]`, and
`_attacca_plans` is what keeps the two from both asking.

**A plan is decided by the next message.** `submit_plan` is Attacca's own tool
and parks the turn the way `question` does, with the plan as its `markdown`
argument. There is no approve call in the protocol: Attacca reads the person's
next message as the decision. So a pending one ends the segment, `decide`
draws the plan and asks, and Enter sends `PLAN_APPROVED` while anything typed
is sent as written. `_answered` reads both tools' results - a `status:
"timeout"` is a wait that ran out, not a decision, and the plan is still open.

**A turn started somewhere else.** The session is the account's, and the web
app posts into the same one. While the prompt is open `_Watch` holds a
`turn_events` stream on it, resumed from `config.ATTACCA_CURSOR` - the last
event this terminal drew, saved with the session file - and `_hear` sorts what
arrives: a `chat_user` this end did not send, a delta or `running: true` is a
turn to show; anything else is a rewrite of something already drawn (a late
title) and only moves the cursor. `app._typed_or_remote` races
`attacca.activity` with the keyboard, and `WEB_TURN` sends the main loop to
`attacca.follow`, which is `_drive` without the three things that are not this
terminal's to do: it sends nothing, answers nothing and cancels nothing. The
frames already read are handed over as the turn's `backlog`, so nothing is
drawn out of order. Three rules keep it honest:

- *One reader per session.* `run_turn` closes the watch before it opens its
  own stream; a watch left open would hear that turn too and draw it again as
  somebody else's. `_open_watch` runs on a worker thread and checks, after the
  call returns, that no turn started while it was opening. And a segment reads
  on a worker thread that notices `stop` only between two reads, so a turn
  waits on `Turn.released` before the watch takes the stream back - otherwise
  the reader on its way out takes one more frame, and if that frame was the
  `running: false` the watch never hears the turn end.
- *Whose message it is.* The stream does not say who sent a `chat_user`. A turn
  started here remembers what it sent (`Turn.sent`) and the events those became
  (`_ours`), so its own question and its own answers to a `question` are never
  shown back as the web app's.
- *When it is over.* A live turn ends on `running: false`. One read back from
  the history has no such frame after its events, so a followed turn also ends
  when the session is not running and nothing has arrived for `FOLLOW_QUIET`.

A question or a plan raised in such a turn is printed, not asked: asked here
as well it would be asked twice, and answered in the web app it would leave
this terminal blocked on nobody. The session is marked `_parked`, and the next
`run_turn` sends at once instead of waiting for the turn to go quiet - that
message is what it is waiting for.

**An artifact is read off the call that made it.** `job_create_artifact` is
Attacca's tool and its result lives on Attacca; `attacca_api` has no call that
reads one back. But the `tool_call` event carries the arguments, and those are
the artifact. `artifact_of` finds title, content and address by the names such
things go under - the tool's schema is not part of what a node is told, so a
name it does not know falls through to the longest string, and from there to
the browser. `/artifacts` re-reads them from `session_history`, with what was
seen live (`_made`) standing in when that call fails.

**`!commands` ride with the next message.** `_with_shell` walks back from the
person's line over the `[Shell] $ …` messages directly above it - the ones no
turn has carried yet, since any turn would have put an answer between - and
puts them in front. A local model needs none of this; it is sent the list.

**The title is read, not written.** `list_sessions` carries each session's
title, and an untitled one reads back under a placeholder rather than as
absent - so `_ensure_session` keeps what the new session was called, and
`session_title` treats exactly that as no title. `title_when_named` waits
briefly the first time, since the title lands a moment after the first message.

**A closed window stops the turn.** `_watch_for_closing` hooks SIGHUP and
SIGTERM for the length of a turn and turns either into the Ctrl+C path -
`cancel_turn`, given `CLOSING_GRACE` seconds - and then `SystemExit`.

**Calls nobody here made.** The node stays announced between turns, so an agent
in the web app can call it while the prompt is open. `app._typed_or_remote`
races the keyboard and the remote against `_attacca_call`, which *looks* at the
inbox and never takes from it, so a call cannot be lost to the keyboard winning
the same race. When the call wins, the half-typed line is set aside and handed
back as `default=`, and the call is served by the main loop outside
`patch_stdout`, where an approval prompt reads the keyboard the ordinary way.
Ctrl+C at that prompt refuses the call; it does not quit.

**What is offered** is `toolspec.native_schema()` plus the MCP tools, as one
capability named `aetheris`; the agent sees them as
`zyris__aetheris_v1__<tool>`, which is how its events name them. `spawn_agent`
and `view_image` are left out - both hand work to the local model - and
`spawn_agent` also refuses outright under a provider that drives its own
turns: started from inside an Attacca turn, it would wait on that same turn.

**Names and shapes** were read off attacca.cc, not guessed: the scopes, the
parameter objects (`create_session_with` takes `{session: …}`), the tool names
in events, `credits_used` as a share of the plan. The spec and zyris-code are
the references: the wire spec in the `docs/` folder of
github.com/attacca-cc/zyris-protocol, and github.com/attacca-cc/zyris-code.

---

## 9. Recipes

### Add a tool

1. `toolspec.py` — a `Tool(...)` entry in `TOOLS`. Parameters in the order the
   handler takes them. Set `optional=True` on anything a call may omit; set
   `block=True` if the value arrives in a raw `<name>` block; add
   `native_description` if the text and native protocols need different words.
2. `tools.py` — write `handle_<name>(...)` and add one line to `_handlers()`.
3. Nothing else. The prompt, the native schemas and dispatch all follow.
   If they do not agree, `_check_registry` raises on the first tool call.
4. If it changes files, add it to `_WRITES_FILES` and `_CHANGES_THINGS`.
   `_WRITES_FILES` is read three times over - auto-commit, the claim check that
   refuses another agent's file, and the claim taken after a write - so one
   line there is all three.

### Add a provider

1. Subclass `providers.Provider`: `name`, `label`, `key_env`,
   `default_base_url`, `list_models()`, `stream()`. A provider that runs the
   agent loop itself sets `drives_turns` instead and owns the whole turn -
   see §8d for what that takes.
2. `stream()` must yield the §3 event shape and nothing else.
3. Set `supports_native_tools` and implement `encode_tools()` if it has a
   function-calling interface; leave both alone if it does not.
4. Register it in `providers.PROVIDERS`.
5. `merge_runs()` if it rejects consecutive same-role messages, `split_system()`
   if it wants the system prompt as its own field. Both already exist.

### Add a slash command

`app.py`, in the command block before `if config.PLANMODE:`. Then add it to the
`SlashCommandCompleter` list in `app.py` and to the help table in `tui.py` -
a command in none of the three lists is a command nobody finds.

### Change what the model is told

`systemprompt.py`. Text used by both protocols goes in the shared body of
`tool_rules()`; text that differs goes in the `_TEXT_*` / `_NATIVE_*` pair. Never
write a second copy - `subagent.py` reads the same function.

---

## 10. Tests

No framework. Each file is a script that prints `[ok]` / `[FAIL]` lines and
exits non-zero on failure. Run them all:

```bash
for t in tests/*.py; do python "$t" || echo "FAILED: $t"; done
```

| File | Guards |
| :--- | :--- |
| `test_registry.py` | The tool table, the prompt and the handlers still describe the same tools (5.1) |
| `test_native_tools.py` | Each vendor's tool-call wire format; both protocols reach the same place (5.3, 5.5) |
| `test_deepthink.py` | Stage sequencing, both early exits, read-only really read-only (§7) |
| `test_git_ops.py` | Commit and undo against real repositories, including undo refusing (5.8); that a signing setup cannot stall or stop an AI commit |
| `test_durability.py` | Atomic writes, including killing a writer mid-write; the token estimate (5.7) |
| `test_subagent.py` | What a sub-agent may do, and that only its report crosses back |
| `test_platform.py` | Waiting-for-input detection on *this* machine. Run it on any new one, especially Windows |
| `test_permissions.py` | What an allow rule covers, and the two ways one used to cover more than it said; that `run_cmd(git *)` does not cover git running another program; that a path rule is about the file however it is spelled - `./`, `..`, absolute, a symlink - and that `copy_file` needs its `dst` allowed too |
| `test_compact.py` | That `/compact` puts the summary in the system prompt and keeps the last exchange, that a focus reaches the summariser, that an earlier summary is summarised rather than lost, and that a failed summary changes nothing |
| `test_instructions.py` | That the instructions files are the person's own, then one per directory from the repository root down to the current one, nearest last; that outside a repository only the current directory's is read; and that a huge file is cut |
| `test_pull.py` | That `/connect ollama <model>` offers to pull a model the daemon lacks and only that, streams the progress, drops the cached answers so the model is ready at once, and that no means nothing is downloaded |
| `test_lsp.py` | That a plugin's `lspServers` is read and checked as Claude Code does, that its server starts only once the plugin is trusted and without the provider keys, that a write is not held up and its new issues - in other files too - reach the model before its next request while other files keep the linter, and that the `lsp` tool's operations reach the server with editor positions converted and answer in Claude Code's words |
| `test_symbols.py` | That `find_symbol` finds definitions and not mentions, names a method's class and signature, honours `.gitignore`, lists references without comments or strings, and re-reads a file that changed |
| `test_commands.py` | That a file in a commands directory is `/<name>`, that `$ARGUMENTS` and `$1`..`$9` take what was typed, that a project's file wins, that no file takes over a built-in, and that the menu offers them |
| `test_diff.py` | That `/diff` lists only the AI's commits this session with their line counts, shows one commit's patch and the net change to the files it touched, and drops a commit `/undo` took back |
| `test_fork.py` | That `/fork` moves the conversation to a new file and title, that what follows goes to the copy while the original keeps exactly what it had, and that both can be loaded |
| `test_session_ops.py` | That `/sessions delete` deletes only after a yes and never the open session, that a typed name cannot reach a file outside the sessions directory, and that `/sessions rename` moves the file to its new title |
| `test_tasks.py` | That `/loop` and `/schedule` read intervals and times as written, that a loop held up runs once rather than catching up, that a task is typed only into an empty prompt, and that a background job's ending - output and exit code - reaches the model mid-turn or by a turn of its own, once |
| `test_isolation.py` | That a sub-agent in a worktree changes nothing here and leaves a branch only when it changed something, that one with no worktree is not started, that `provider:model` runs it elsewhere and an unusable provider is refused before any request |
| `test_project_dirs.py` | That `/init` writes the instructions file the directory already has, or the AGENTS one, and the prompt reads it after; that `/add-dir` makes reads there unasked and tells the model |
| `test_hooks.py` | That a failing `pre_tool` hook refuses a call before it runs and says why, that a `post_tool` hook's complaint travels with the result, that `match` is a permission rule, that no hook gets the provider keys, and that a project's `.hooks.json` runs nothing until trusted |
| `test_trust.py` | That a project's `.mcp.json` starts nothing and its `.permissions.json` allows nothing until trusted, that a no lasts the session and a yes lasts until the file changes; that `get_url` is never handed a secret, never reaches this machine or its network (checked at each redirect), and asks before a long URL; that a read outside the project is asked about; that no file tool writes the home's control files, even under `/automode` or through a symlink |
| `test_paths.py` | That state resolves under `~/.aetheris` and never into the working directory |
| `test_terms.py` | That the terms are shown before anything runs, asked once, and never assumed from a pipe |
| `test_tool_parsing.py` | The text protocol's repair engine: the shapes it reads, and the ones it refuses |
| `test_retry.py` | That a 429, a 5xx or a dropped connection is retried with backoff or `Retry-After`, a 4xx is not, and a reply that has started is never started over |
| `test_sse.py` | That an event stream is read whether or not it came gzipped, still event by event, and that a gzipped Anthropic reply comes through as text |
| `test_ollama_wire.py` | The real `aetheris -p` in its own process against `tests/fakes/fake_ollama.py`, a scripted Ollama on a real port: the text protocol for a model with no tool template and the native one for a model with one, a raw `<content>` block reaching the file unescaped, ndjson cut mid-tag and mid-character, a 503 retried, a model that is not installed; and that a project's planted module cannot reach the lint check and `get_url` cannot reach a tailnet. `.github/workflows/ollama.yml` runs it again on Linux, macOS and Windows against the command `pip install .` installs (`AETHERIS_WIRE_COMMAND=aetheris`) |
| `test_headless.py` | That `-p` writes only the answer or one JSON object to stdout, with every tool call and its outcome, and fails with an exit status; that `stream-json` is one event per line, start to result, with each tool call announced before its result |
| `test_bench.py` | That the benchmark graders pass a right answer and fail the wrong ones small models give, and that the edit fixture still carries its bug |
| `test_search.py` | That `search_in_file` honours `.gitignore`, skips binaries, narrows by glob, shows context, and says the same with or without ripgrep; that a symlink out of the project is neither searched nor listed |
| `test_loops.py` | That the same call a third time is warned and a fourth refused, that a write resets the count, and that refusals in a row still end the turn |
| `test_todos.py` | That the checklist is read in any shape, reminded on what is sent but never stored in the history, and kept with the session |
| `test_resume.py` | That `--resume` and `-c` resolve on the command line, and refuse rather than guess |
| `test_tool_reporting.py` | That the result markers are read as anchors (5.9), and that nothing warns onto stderr mid-tool |
| `test_mentions.py` | What `@` attaches, what it refuses to, that the menu reads the real directory, and that the command menu previews what each command does and what may follow it |
| `test_qr.py` | That a symbol is one a scanner can read: read back through its own format bits, zigzag and blocks, every block still satisfies its parity (§8c) |
| `test_zyris.py` | The wire against a server written from the spec: msgpack handshake, answers by id, a stream with a gap failed rather than delivered, in-flight calls failed on a drop and tools re-announced after it, a refused or revoked credential that stops redialling (§8d) |
| `test_attacca.py` | Pairing at the server's pace, a turn drawn by `stream_reply`, a stale `running: false` not ending a turn, a deny rule refusing the agent's call, a busy session waited out, Ctrl+C reporting what was seen, an idle call closing the prompt and keeping the half-typed line (§8d); a plan decided by the next message, a web-app turn followed live and from the cursor, an answer in parts kept whole, and the title read from Attacca |
| `test_resize.py` | That a resize under the prompt closes it once the size settles, keeps the half-typed line, and redraws the banner and conversation for the new size; that Ctrl+C at the prompt reaches the main loop |
| `test_interrupt.py` | That one Ctrl+C stops what is running and only a second inside the window leaves, that a press is counted once however it is caught, that it is put off where nothing is listening, and that a stream nobody reads is closed |
| `test_select.py` | That the ledger wraps where the terminal does, a selection stays inside its block and its text, the copy is the line as written, both kinds of mouse report are read alike, a drag scrolls back with the wheel or the top edge and the screen is put back, and a paste is shown as its size |
| `test_sidebar.py` | That the right-hand panel opens only past 120 columns - never under `-p` - and is erased when the terminal narrows, that its todo, sub-agent, background, shell, MCP and changed-file sections appear only while they have something to list and in the order `SIDEBAR_SECTIONS` gives, that a section of the person's own shows a text, either end of a file or a command's output without holding up the drawing, that the folder and branch stay at its foot, and that it is off the screen while `input()` waits for a line |
| `test_wrap.py` | That a long thought, tool result, argument or quotation is cut to the window by cells - wide characters and colour codes included - so every row keeps its rail |
| `test_remote.py` | That no token, a nearly-right token and a foreign `Host` each get nothing, that a `.env` value does not go out over the wire, that a stale question cannot be answered, and that closing the door frees the port (§8c) |
| `test_channel.py` | That another harness's file cannot be written from here, that a claim dies with its terminal, that a message sent mid-turn is read inside that turn rather than after it, and that concurrent writes to the board lose nothing (5.11, §8) |
| `test_hashline_edit.py` | That an anchor reaches the line it names, and that a stale one is refused rather than applied a few lines off (5.12) |
| `test_encoding.py` | That a CP949 file is read under its real anchors, edited and replaced in CP949, and that a character it cannot hold is refused with nothing written |
| `test_vm.py` | That `run_python` takes its code as a raw block, remembers between calls, and says the namespace is gone every way it can die (§8a) |
| `test_usage.py` | That a turn's requests are counted as one turn, that a resumed session carries on past its own, and that a session recorded before turns existed still renders |
| `test_settings.py` | That `/set` records only what changed, that a broken settings file still starts, that a saved API key can be deleted, and that the banner fits the terminal |
| `test_caching.py` | That the cache breakpoints reach Anthropic, that all three hosted providers' cache counters are read back, and that the prefix this harness builds is byte-stable enough to cache |
| `test_verify.py` | That auto-verify picks the right check, runs it once per turn, refuses one it cannot run, and turns off a suite that will not finish (§7a) |
| `test_mcp_lazy.py` | That a big MCP server is announced rather than described, that asking for it hands over the parameters, that a call to an unloaded one still works, and that names and schemas cannot come apart (5.13) |
| `test_asides.py` | That what `/help` or a listing printed is kept beside the transcript, never for a command that can print a key, saved with the session, and drawn again between the messages - or the turns - it came after, on a resize and on a resume |
| `test_claudesetup.py` | That Claude Code's skills and `claude mcp add` servers are used only after a yes in the start-up checklist, that `/skills enable|disable` and `/mcp enable` change the answer, that a changed command is asked about again, and that one gone from Claude Code is said once |
| `test_listing.py` | That a `/skills`, `/mcp` or `/plugin` taller than the terminal opens as a browse-mode picker whose Enter prints one in full, that one which fits or has no terminal is printed as before, and that `/plugins` is `/plugin` |
| `test_pager.py` | That the viewer scrolls by line, page and end and wraps by cells, that a report taller than the terminal opens in it and leaves one line (one that fits, a sub-command that asks, or no terminal: printed as before), that `/sessions` lists every session, that `!` output shows 5 lines, and that a completion menu that pushed the screen up gives its rows back when it closes |
| `test_mcp_cancel.py` | That Ctrl+C while servers connect gives up on them at once, leaves them failed with a retry hint, and their processes are closed behind it |
| `test_startup_speed.py` | That the first prompt opens before the SessionStart hooks end and before Ollama is asked, and the first line waits for both, that start-up connects the MCP servers in the background and the first turn waits for them (Ctrl+C skips), that `/connect`'s menu and provider list never ask Ollama, that one Ollama client serves a loop's requests, that start-up leaves bs4 unloaded, and that the prompt completes on a thread |
| `test_mcp_disable.py` | That `/mcp disable <name>` keeps a server off across a reload through `MCP_DISABLED`, never edits its file, and `/mcp enable` brings it back |
| `test_tdd.py` | That `/tdd` reaches a test file however its path is written, refuses in `dispatch_tool` - a shell command that writes one too -, holds nothing on disk, and lifts itself (§7a) |
| `test_malformed_state.py` | State that is not the shape the code assumed: a message with no content, a hand-edited `memory.json`, a setting of nought - and that writing a file through a tool is atomic and leaves its line endings alone (5.7) |
| `test_memory.py` | That a memory marked `important` reaches the prompt a session opens on, that the mark survives being saved over, and that the block is capped and byte-stable (5.15) |
| `test_images.py` | That an image is recognised by extension and by its bytes, that a large one is resized and relabelled as what it became, that all four wire shapes are right with the cache breakpoint still on the text, and that a model which cannot see is found out before the request (5.17) |
| `test_notes.py` | That a note is one markdown file whose name is its id, that projects do not share notes while a subdirectory shares one, that a model-chosen id cannot write outside the notes directory, and that the prompt gets sorted titles only (5.16) |
| `test_keys.py` | The harness's own keys: hidden in every tool result and never filled back in, `providers.json` refused to every tool by any path, absent from the model's environment, moved into a (fake) keyring with the file as fallback, and the home closed to other accounts |
| `test_vault.py` | That a `.env` value never reaches the model by any route, nor a credential in the environment, that a placeholder reaches the shell as the real key, and that a file is neither how it gets out nor how it is lost (§8b) |
| `test_secrets.py` | That every listable leak a review found is hidden (sub-folder and same-name `.env` values, BOM, trailing comments, multi-line keys, URL/JSON/base64 forms at any alignment, every entry of the credential files) and plain values are not; that a call using a secret runs only under an exact command rule, a host grant for a `call_api` URL, or SECRET_USE (ask with a real terminal timeout, blind with no output kept anywhere, deny), and waits in /secrets otherwise; that grants go to the permission file in use and a model-rewritten one is not trusted; that an auto-commit holding a secret, or one git cannot diff, is not made; and that only a real git-ignored `.env*` is filled in, after a yes |
| `test_docs.py` | That this file, `README.md` and `docs/` still describe the program that exists, and that README stays a short page |
| `test_compat.py` | That the commands, settings, tool names and files people build habits on are still there under the same names (5.14) |

`test_docs.py` is why the two documents can be trusted: it fails if either names
a file, function or setting that is gone, if the user docs (`README.md` and
`docs/`) miss a tool or a slash command, or if a number stated here stops matching the code. Prose cannot
be generated from the source the way the tool schemas are, but it can be held to
it.

`tests/fakes/` holds stand-ins that are not tests - CI runs every
`tests/*.py`, and nothing below it. `tests/fakes/fake_ollama.py` also runs on
its own for driving the real TUI by hand: `python tests/fakes/fake_ollama.py
--port N --script scenario.json`, then a throwaway `AETHERIS_HOME` whose
`settings.json` sets `OLLAMA_HOST` to it, and `AETHERIS_ACCEPT_TERMS=1`.

`test_platform.py` runs the whole suite twice on Linux, the second time with
`/proc` switched off - which is exactly the code Windows and macOS take.

---

## 11. Things that surprise people

- **Importing `config` builds no prompt.** `app._compose_system_prompt` does,
  each time a conversation starts or is refreshed. See 5.2.
- **There is no `tool` message role.** Tool results are user messages.
- **`toolspec.py` imports nothing local** and must stay that way.
- **`git_ops._git` never raises.** No git installed is a "no", not a crash.
- **Ollama's tool support is per model.** `providers.OllamaProvider.supports_native_tools`
  is a property; reading it off the class gives you the property object, not a bool.
- **Ctrl+C is not `asyncio.run`'s here.** `app._own_ctrl_c` replaces its SIGINT
  handler; a `KeyboardInterrupt` you see in a turn is `_Signalled`, and it comes
  with a cancellation that has to be absorbed. See 5.18.
- **The mouse is the program's while the prompt is open.** `MOUSE_SELECT` is
  on by default: a right click is reported rather than pasted, so `promptkeys`
  pastes, and the first notch of the wheel is spent handing the mouse back to
  the terminal. See 5.19.
- **`print` is recorded.** `sys.stdout` is a `screen.Recorder`; writing to
  `sys.__stdout__` directly leaves a row the ledger does not know about.
- **`stream_reply` returns text only.** Native tool calls come back through the
  `calls_out` list you pass in.
- **The token estimate calibrates itself** against `prompt_tokens` from each
  provider. There is no bundled tokenizer, deliberately: `cl100k_base` is not
  the tokenizer of any model this runs against.
- **Sub-agents and deepthink both run through `dispatch_tool`**, so permission
  rules apply to them exactly as to the assistant. Neither is a way around a
  `deny`.
- **What `/set` may change is derived, not listed.** Any `UPPER_CASE` name in
  `config.py` holding a number, switch, string or list is a setting; the
  exceptions are named in `config._NOT_A_SETTING`, because they are far fewer
  and far more stable than an inclusion list would be. `settings.json` records
  only the values that differ from this file's, so a default improved in a
  later release still reaches anybody who never overrode it.
- **`_get_conv_pairs` does not count turns**, and `/usage` no longer calls its
  answer one. It opens a new block at every user message that is not a tool
  result, and the harness writes several of those itself - each of deepthink's
  six stage instructions, the nudge after an empty reply, the one after an
  unparseable call, a channel note, a `!` command. One question answered by
  deepthink is one turn and seven blocks. It is the right unit for what it is
  for, which is what compression keeps or drops.
- **Only Anthropic needs code to cache a prompt.** OpenAI and Gemini cache
  automatically above a per-model minimum; Anthropic caches nothing without a
  `cache_control` breakpoint. Its render order is `tools` -> `system` ->
  `messages`, so the one marker on the system block covers the tool schemas
  too - `providers._cached_system`. What all three needed was the *reporting*:
  a prefix match fails silently, as a bill rather than an error.
- **The tool list costs the same wherever it travels.** Over the text protocol
  it is in the system prompt; over a native interface it is in the request's
  own `tools` field. Against gemma4:e4b the two prompts come to 6,013 and 5,958
  tokens - a difference of 55. `tui._fixed_overhead` adds the schemas back in
  for the native case, because counting `messages[0]` alone would report 1,866
  and hide two thirds of what each request actually pays.
- **`config.token_history` has one entry per request to the model, not per
  turn.** A question answered with four tool calls leaves five entries. They
  carry the turn they belong to, and `context.token_turns` is the only thing
  that groups them - `/usage` and the end-of-turn token line both read it, so
  they cannot disagree about what one question cost.
- **`run_python` keeps a process alive between calls**, and it is the same
  process for the whole session. A `reset` is the model's way to empty it; a
  timeout or a crash empties it whether anyone wanted that or not.
- **A `reset` argument is read with `tools._truthy`, not `bool`.** A model that
  sends `"reset": "false"` means the opposite of what a non-empty string is
  worth, and getting that backwards throws away everything it was working with.
