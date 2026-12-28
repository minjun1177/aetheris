# Slash Commands

[← README](../README.md)

## Slash Commands

The interactive terminal supports special slash commands to control options and inspect state:

A report taller than the terminal - `/help all`, `/diff`, `/context`, `/system`, `/models` and the like - opens in a viewer instead of scrolling its top off the screen: `↑↓` a line, `PgUp`/`PgDn` or `Space` a page, `Home`/`End` the ends, `q`, `Esc` or `Enter` closes it and puts the screen back, with one line saying it was shown. `/skills`, `/mcp` and `/plugin` open as a list to pick from instead. Driven from the remote, or with no terminal, everything is printed as before.

| Command | Description |
| :--- | :--- |
| `/help` | The six commands most sessions need, and the two prefixes. `/help all` lists every command and the keys |
| `/usage` | Token cost per turn, as an ASCII chart, plus the cumulative total and what every request pays before the conversation starts. One bar is one thing you asked for, tool calls included |
| `/doctor` | One screen of checks: Python and version, whether the provider answers, config files that will not read or wait to be trusted, MCP servers, `git`/`rg`, the clipboard, the terminal, the status line and your own sidebar sections. Each problem comes with what fixes it. Changes nothing |
| `/model` | Show the connected provider and pick another of its models |
| `/models` | List the models the connected provider offers |
| `/context [tokens]` | The context window of the model in use, where the number comes from - set here, reported by the model, or `NUM_CTX` - and where compaction starts. `/context 200k` sets it for this model only; `/context default` takes it back. Kept per model, in `providers.json` |
| `/effort [level]` | How hard the model in use reasons. Alone it offers the levels in its provider's own words - Anthropic `low` to `max`, OpenAI `none` to `max`, Gemini `minimal` to `high`, Ollama what the model lists in `/api/show` for a model that thinks (`off`/`on` for most, named levels for a few; all of `off`/`on`/`low`/`medium`/`high` where Ollama lists none). `default` leaves it to the model. Kept per provider; only a turn's requests carry it, not the short side calls |
| `/update` | Ask PyPI whether a newer Aetheris is out, and install it if you say yes - with pip, pipx or uv, whichever installed it. A git checkout is told to `git pull` instead |
| `/changelog` | What is new in the version you run and in the ones after it, so before an `/update` it says what is coming; what stands under Unreleased comes with a later version. Read from GitHub; a git checkout reads its own `CHANGELOG.md` |
| `/restart` | Start Aetheris again in the same terminal, in this conversation, with the options you started it with and what you switched for this session (`/automode`, `/planmode`, `/add-dir`, the model) - after `/update`, or an edit to `sidebar.json`. Running jobs, open shells, `/loop` and `/schedule` tasks, an armed `/tdd` and the remote's link end, so it asks first when there are any, and when the conversation could not be saved; `run_python` variables and what `/rewind` could take back are gone too. Not taken from the phone |
| `/clear` | Clear the terminal display and reset conversation history |
| `/sessions [words]` | Every saved session, newest first, as a list: the arrows and `PgUp`/`PgDn` move, `Enter` opens the one under the cursor, `Esc` stays. Words after it narrow the list first. With no terminal to draw on it is numbered, the newest 15: answer with a number or a few letters of a title, or press Enter to stay; letters that fit several narrow the list and ask again. Words that are in no title are looked for in what you and the model said, and each hit shows the passage it was found in |
| `/load <id or title>` | Open a saved session directly, found by id or title. On its own it is `/sessions` |
| `/sessions delete [title]` | Pick a saved session from the list - or the one a few letters of its title name - and delete its file, after a yes. The session you are in is refused: `/clear` or `/load` another first |
| `/sessions rename [title]` | Pick a saved session and give it a new title; its file is renamed to match. Picking the one you are in is `/title` |
| `/loop <interval> <prompt>` | Send a prompt now, then every interval - `/loop 5m check the CI and fix what fails`, `/loop 1h30m /compact`. Intervals are `90s`, `5m`, `2h`, `1h30m`, at least 10s. It is typed into the prompt when the prompt is empty, never over a half-typed line or in the middle of a turn; a run held up by a long turn goes once, not once per missed interval. Alone it is `/tasks` |
| `/schedule <when> <prompt>` | Send a prompt once, later: `in 20m`, `20m`, `at 14:30` (tomorrow if that has passed), or `2026-11-21 09:00`. The same rules as `/loop`. Alone it is `/tasks` |
| `/tasks` | The loops, scheduled prompts and background commands of this session, with when each runs next or how it ended |
| `/tasks stop <id or all>` | Stop one - `l1`, `t1`, `b1` - or every one. Loops and schedules last only as long as the session; nothing is left running after it |
| `/init [focus]` | Have the model study the project and write its [instructions file](configuration.md#instructions-files) at the root - the AGENTS name when there is none, or the one the directory already has, improved rather than shadowed by a second. One of those file names typed after it is the file written; anything else is what to pay attention to. The system prompt reads it again as soon as that turn ends |
| `/add-dir [path]` | Make another directory part of the project for this session: reading there is not asked about, and `accept-edits` edits there without asking, as in the working directory. The model is told the path. Alone it lists the directories |
| `/title` | Show the current session's title and id |
| `/title <name>` | Retitle the current session and rename its file to match |
| `/fork [title]` | Carry on in a copy of this conversation, under a new id and title (`<title> (fork)` when none is given). The original stays saved exactly as it was, and `/load` goes back to it. Only the conversation is copied; files on disk are shared |
| `/export [filename]` | Export current chat history into a Markdown file. A file that already exists is never written over |
| `/backup [file]` | Move your setup to another machine: choose, from a list, which parts of `~/.aetheris` go - settings, providers and models, API keys, MCP servers, MCP login tokens, permissions, hooks, memory, skills, custom commands, plugins, sessions, input history - and they are written to one zip (`aetheris-backup-<date>.zip` by default, `-2`, `-3` for a second and third that day), readable by you only (on Windows the file takes its folder's permissions). API keys and MCP tokens go in plain text: choosing either is warned about and asked a second time before anything is written. Checkpoints and anything tied to this machine's paths are not offered |
| `/restore <file>` | Bring in a `/backup` on this machine: choose which of its parts to take. A part already here is asked about before it is replaced - a no keeps it, and in a folder (skills, sessions) keeps every file already there while the new ones arrive. API keys go to this machine's keyring where it has one. `/restart` to use restored settings, providers and MCP servers |
| `/rewind [n]` | Take back the last prompt and everything said and done after it - or the last `n` - and put that prompt back in the box to edit or send again. With no `n` and more than one prompt to take back, the prompts are a list, newest first: `Enter` goes back to before the one under the cursor, `Esc` takes nothing back. When those turns changed files it lists their AI commits, and any write git did not commit, and asks whether to take those back too: `y` undoes them newest first, the way `/undo` does, and stops at a file changed since or a commit that is not theirs; `n` (or no answer) leaves the files for `/undo`. It reaches the prompts sent since the conversation was opened, up to 20 |
| `/compact [focus]` | Summarise the conversation now rather than when the window is nearly full. The summary goes into the system prompt and the last exchange stays as it was. Anything after the command tells the summariser what it must keep in full, e.g. `/compact the failing test in parser.py`. A summary already there is folded into the new one |
| `/btw <question>` | A side question: answered from the conversation so far, with no tool run and nothing kept, so the next turn never sees it. The answer is drawn in a panel of its own rather than as a turn, and Esc, Enter or Space dismisses it and puts the screen back as it was, leaving one line to say an aside was asked. **`f` keeps it instead**: the question and the answer join the conversation as a turn, and the next turn sees them. Either way the aside is saved with the session's record straight away. From the remote, or with no keyboard, the panel stays. The request is the conversation as it stands plus the question, so a provider's prompt cache still applies |
| `/copy [n] [file]` | Copy the latest answer - or the `n`th latest - as it was written, without the frame a code block is drawn in. An answer with code blocks asks which: the whole of it, or one block. With a file name it is written there instead, and never over an existing file |
| `/system <prompt>` | Set a custom system persona or reset to default (`/system reset`) |
| `/artifacts [open] [n]` | What an Attacca agent made in this session: shown here, or opened in the browser |
| `/skills` | List discovered skills with their descriptions and paths. Taller than the terminal, it opens as a list to move through (↑↓, PgUp/PgDn; Enter prints one in full), as `/mcp` and `/plugin` do |
| `/skills reload` | Rescan the skill directories and refresh the system prompt |
| `/skills enable <name>` · `/skills disable <name>` | Use, or stop using, one of Claude Code's own skills (`~/.claude/skills`) |
| `/skill <name>` | Load a skill into the current conversation by hand |
| `/commands` | Your own commands: a prompt saved as `~/.aetheris/commands/<name>.md` or `.aetheris/commands/<name>.md` is `/<name>`. See [Your Own Commands](skills-and-mcp.md#your-own-commands) |
| `/mcp` | Show every configured MCP server, its state, and what it exposes |
| `/mcp tools [server]` | Expand the tool list of one or every connected server. Taller than the terminal, it is a list to move through: Enter shows one tool in full, with what it takes |
| `/mcp resources [server]` | List the resources the servers expose |
| `/mcp reload` | Re-read the config files and reconnect every server |
| `/mcp connect <name>` | Reconnect a single server |
| `/mcp disable <name>` · `/mcp enable <name>` | Keep one or more servers off, across sessions (`MCP_DISABLED`), or turn them back on - including a Claude Code server you said no to |
| `/mcp login <name>` | Type in the server's `${user_config.*}` keys, or log in with OAuth in the browser |
| `/mcp logout <name>` | Forget the server's stored keys or OAuth login |
| `/mcp prompt <server> <name> [k=v]` | Run a prompt template the server offers |
| `/mcp <on/off>` | Attach or detach every MCP server for this session |

Two prefixes act on the message itself rather than being commands:

| Prefix | Description |
| :--- | :--- |
| `@<path>` | Attach a file (or a directory's listing) to this message. Typing `@` opens a completion menu of the current directory - arrows to move, Tab to insert |
| `!<command>` | Run a shell command yourself. It skips the approval prompt, because you typed it, and its output is added to the conversation - unless `RETURN_SHELL_OUTPUT` is off. Its first 5 lines are shown under it, and how many more there are; `Ctrl+O` shows all of it |

More commands:

| Command | Description |
| :--- | :--- |
| `/connect [provider] [model]` | Connect a provider, or pick one interactively |
| `/connect attacca` | Pair this machine with Attacca by a code (once), then pick an agent |
| `/connect status` | Show every provider and whether it is usable |
| `/connect forget <provider>` | Delete the API key saved for a provider. An environment variable is left alone, and said so |
| `/perms` | Show the active tool permission rules |
| `/perms reload` | Re-read the permission rule files |
| `/perms allow <rule>` | Add an allow rule, e.g. `/perms allow run_cmd(git *)` |
| `/perms deny <rule>` | Add a deny rule |
| `/secrets` | The `.env` and credential files hidden from the model, `SECRET_USE`, and the calls not run because they use a secret - see [A command that uses a secret](permissions.md#a-command-that-uses-a-secret) |
| `/secrets run <n>` | Run one of those now, with the secret filled in; the model is told how it went |
| `/secrets forget [n]` | Drop one of them, or all |
| `/secrets rules` | Where each `.env` value may be sent without asking, and `SECRET_RULES` |
| `/secrets allow <NAME> <host>` | Let a `.env` value go to a host (`*.example.com` works), kept in `.permissions.json` |
| `/secrets remove <NAME> [host]` | Take that back, for one host or all |
| `/hooks` | Show every hook that will run, by event, and any file that is not trusted or cannot be read. See [Hooks](hooks.md) |
| `/hooks reload` | Re-read `~/.aetheris/hooks.json` and the project's `.hooks.json` |
| `/plugin` | (`/plugins` too) At a terminal, Claude Code's plugin screen: **Discover** (your marketplaces' plugins), **Directory** (Claude's plugin directory), **Installed**, **Marketplaces** and **Errors** tabs - ←→ or Tab between them, type to search, Enter opens a row and offers what can be done with it (install, turn on or off, update, uninstall; add, update or remove a marketplace). Elsewhere, the list of plugins (installed here, Claude Code's, your own folders): source, version, what each provides, on / off / untrusted / problem. See [Plugins](skills-and-mcp.md#plugins) |
| `/plugin add <dir>` | Use a plugin folder; kept in `~/.aetheris/plugins.json`. Asks once before anything of it runs |
| `/plugin remove <name>` | Stop using a plugin folder you added, or uninstall one installed here (Claude Code's own are never touched) |
| `/plugin search <text>` | Find plugins in your marketplaces and, once you allow it, Claude's plugin directory. See [Marketplaces](skills-and-mcp.md#marketplaces) |
| `/plugin install <name>[@<marketplace>]` | Install a plugin from a marketplace, or a directory listing by name; asks before anything of it runs |
| `/plugin update [name]`, `/plugin uninstall <name>` | Newer versions of the plugins installed here; remove one |
| `/plugin marketplace [list \| add <source> \| update [name] \| remove <name>]` | Marketplaces: `owner/repo`, a git URL, a `marketplace.json` URL or a folder |
| `/plugin directory [on\|off]` | Whether Claude's plugin directory is used - an unofficial API, asked about once |
| `/plugin enable <name>`, `/plugin disable <name>` | Turn a plugin on or off in Aetheris. When two share a name, `<name>@<market>` names one installed here; `/plugin`'s Installed tab picks any |
| `/agents` | Show the other harnesses running in this project, what they hold, and what has been said |
| `/agents defined` | List the sub-agents defined by agent files (`.claude/agents`, `.aetheris/agents`) |
| `/agents say <text>` | Say something to all of them yourself |
| `/agents release <path>` | Take a file back from the agent holding it |
| `/agents [on/off]` | Whether this session appears on the board at all |
| `/remote [on/off]` | Whether this session can be driven from a browser. On its own it says which, and reprints the link |
| `/remote on lan` | Open it to this machine's network rather than to this machine only. One already open here moves there: the link changes, and the old one opens nothing. `/remote off` first to go back |
| `/remote qr` | The link as a QR code, for pointing a phone at |
| `/remote forget` | Drop every browser that has paired; the link still works |
| `/vm` | Show the `run_python` scratch process: whether it is up, what it has run, and the directory it runs in |
| `/vm reset` | Throw away every variable the model left in it |
| `/vm stop` | End the process; the next `run_python` starts a fresh one |
| `/set` | Every setting that can be changed, and which ones you have changed |
| `/set <NAME> <value>` | Change one, e.g. `/set NUM_CTX 32768`. Saved for next time |
| `/set <NAME> default` | Put it back to what `config.py` says |
| `/mode [name]` | How much runs without asking. `manual`: every guarded tool asks. `plan`: a plan is submitted for approval before anything changes. `accept-edits`: writing, editing, copying and moving files inside the project runs without asking, while commands, deletes and anything outside the project still ask. `deepthink`: one request becomes the deepthink pipeline. `auto`: nothing asks. Alone it lists them; with a name it switches, for this session only. A mode is a combination of `PLANMODE`, `ACCEPT_EDITS`, `DEEPTHINK` and `AUTO_ALLOW`, so `/set` saves one for next time. Shift+Tab at the prompt moves to the next |
| `/set <SWITCH> on/off` | The on/off switches are settings like any other: `DEEPTHINK`, `PLANMODE`, `AUTO_ALLOW`, `AUTO_VERIFY`, `GIT_AUTO_COMMIT`, `AUTO_TITLE`, `SHOW_THINKING`, `RETURN_ALL_FILE_CONTENT`, `SAVE_CHAT_HISTORY` - saved for next time. `/set` on its own shows where each stands |

The nine commands those switches used to be - `/deepthink`, `/planmode`, `/automode`, `/autoverify`, `/autocommit`, `/autotitle`, `/think`, `/fullcontent` and `/record` - still answer, as they always did: for this session only, and each says once that `/set` is the way that lasts. They are no longer in `/help` or the menu.

| Command or key | Description |
| :--- | :--- |
| `/undo` | Take back the last file change the AI made: its commit, or - for a write git did not commit, or outside a repository - the copy taken before it |
| `/diff [n\|all]` | What the AI committed since the harness started: numbered, oldest first, with lines added and removed per file. `/diff 2` shows that commit's patch; `/diff all` the net change to every file the AI touched, against how it stood at the start. Patches are drawn as an edit's diff is: each file with how much changed, numbered rows on red and green, the changed words marked. Your own commits are not listed, and an undone commit disappears |
| `/tdd <request>` | Run one request with this project's test files locked |
| `/tdd` | Arm that for your next message |
| `/tdd off` | Lift it without sending anything |
| `/exit` or `/quit` | Exit the application |
| `Ctrl+C` | Stop what is running: a reply being written, a tool, a `!command`. The conversation keeps what was said and done up to then, and the prompt comes back. Pressed again within a second it exits - once is never enough to close the program, wherever it is pressed. How to leave is said under the prompt, where the mode is, rather than above it |
| `Ctrl+D` | Exit at once |
| `Shift+Tab` | Next mode: `manual` → `plan` → `accept-edits` → `deepthink` → `auto` → `manual`. The mode in force is shown under the prompt (`⏵⏵ accept edits on (shift+tab to cycle)`). For this session only - see `/mode`. With the completion menu open it steps back through the menu instead. It works while the model thinks or answers too: the next tool call is asked about, or not, under the new mode |
| `Esc` | While a turn runs - a reply streaming or a tool at work: stops it, as one Ctrl+C does - what was already said and done stays in the conversation, the cut-off reply does not - and the prompt opens for what to do instead. Anything typed meanwhile is on it. Never quits the program |
| `Ctrl+O` | While a reply streams: opens this reply's thinking where it is - what it has thought so far included, then the rest live - and pressed again folds it back to its one `✻ thought` line, in place, however often it is pressed; a reply with no thinking has nothing to open, and the press only sets whether the next one is shown; other keys typed meanwhile show in the box under the answer, and are still in it at the next prompt - unless Enter is pressed: then the line is queued (`↪ queued`) and the model reads it before its next step in the same turn, or, if the turn ends first, it is sent as the next prompt. At the prompt: a toggle. The first press opens, where they are on screen, the parts that were cut - each hidden thought, each call whose arguments were cut to fit, each tool or `!command` result shown only in part - and leaves everything else on screen as it was; the prompt's status line says `◆ expanded · Ctrl+O collapses`. Only a screen with nothing marked as cut - a session saved by an older version - is drawn again whole instead. The next press puts the screen back exactly as it was before the first - token lines, commits and spacing included - rather than drawing it again. Sending a message while expanded puts it back too, with the message under it; a resized window is drawn again for its new width instead. Hidden thinking leaves a `✻ thought for 2.3s · Ctrl+O shows it` line where it was. The record is saved with the session, so a session loaded with `/sessions`, `-c` or `--resume` is drawn from it and Ctrl+O shows its thinking and tool output again (the newest 1,000,000 characters of it). `/clear` starts the record again. What a listing command printed - `/help`, `/skills`, `/mcp`, `/plugin`, `/commands`, `/hooks`, `/perms`, `/context`, `/usage`, `/doctor`, `/diff` and the like, never `/remote` or `/connect` - is kept with it too, so a resized window or a resumed session shows it again where it was typed - one that was shown in the viewer, as its one line. Whatever was half-typed is put back |
| Mouse drag | Select and copy what is above the prompt: a thought without its `│`, an answer without what is under it. The highlight flashes and `⧉ copied` appears under the prompt |
| Right click | Paste. The terminal's own right-click paste stops while the mouse is the program's, so the program does it |
| Mouse wheel | Scroll back through what is above the prompt, drawn from the program's own record - a drag still works on what it brings back. With the button held, it scrolls the drag: the selection runs on into what had scrolled off the top. Any key goes back to the bottom. While a turn runs the answer waits for that, and is written when the view is back |
| Drag held at the top edge | Scrolls back a row at a time, selecting as it goes; at the bottom edge, once scrolled back, it comes down again. Letting go copies and puts the screen back |
| `Shift` + drag | The terminal's own selection, as it was |

**Important:** a terminal reports all of the mouse or none of it, so while
`MOUSE_SELECT` is on and the prompt is open the wheel is the program's too.
It scrolls the rows above the prompt from the program's own record of them -
the last 5,000 rows, not the terminal's scrollback from before it started -
and the prompt says `⇡ N rows up`. A key, new output or a finished copy puts
the screen back as it is. Only while the prompt does not yet know where it
is on the screen does the wheel hand the mouse back to the terminal instead.
`/set MOUSE_SELECT off` gives the mouse back for good.
